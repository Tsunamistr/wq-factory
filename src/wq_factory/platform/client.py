"""WorldQuant BRAIN HTTP client."""

from __future__ import annotations

import random
import json
import threading
import time
from pathlib import Path
from typing import Any

import requests

from ..config import Config
from ..logging import get_logger
from ..utils.retry import backoff_delay
from .auth import Authenticator, Credentials, load_credentials
from .cache import cache_key, read_cache, write_cache

logger = get_logger("platform.client")

_correlation_lock = threading.Lock()
_last_correlation_request = 0.0


def _wait_correlation_slot(rate_per_minute: float) -> None:
    """Global token spacing for the correlation endpoints."""
    global _last_correlation_request
    rate = max(1.0, float(rate_per_minute))
    interval = 60.0 / rate
    with _correlation_lock:
        now = time.time()
        wait = _last_correlation_request + interval - now
        if wait > 0:
            time.sleep(wait)
        _last_correlation_request = time.time()


_check_lock = threading.Lock()
_last_check_request = 0.0

# /data-fields allows 1 request/second AND 30 requests/minute; pacing at
# ~27/minute avoids the minute-bucket 429s that a burst of dataset scans
# otherwise produces.
_datafield_lock = threading.Lock()
_last_datafield_request = 0.0


def _wait_datafield_slot(rate: float = 0.45) -> None:
    global _last_datafield_request
    interval = 1.0 / max(float(rate), 0.1)
    with _datafield_lock:
        now = time.time()
        wait = _last_datafield_request + interval - now
        if wait > 0:
            time.sleep(wait)
        _last_datafield_request = time.time()


# --- global hourly request budget -------------------------------------------
# BRAIN exposes RateLimit-Remaining / X-RateLimit-Remaining-Hour (2000 per
# rolling hour on this account). Checks, correlations, PnL recordsets, dataset
# scans and simulation POSTs all draw from the same bucket, so a busy check
# queue can starve simulations even though it never occupies a simulation
# slot. Keep a local sliding-window cap with headroom.
_HOURLY_LOCK = threading.Lock()
_HOURLY_TIMES: list[float] = []
_RATE_STATE: dict[str, float] = {}
_LAST_RATE_LOG = 0.0


def _hourly_slot(max_per_hour: float) -> None:
    """Block until this process is below the hourly request budget."""
    budget = max(1.0, float(max_per_hour))
    while True:
        with _HOURLY_LOCK:
            now = time.time()
            cutoff = now - 3600.0
            _HOURLY_TIMES[:] = [ts for ts in _HOURLY_TIMES if ts >= cutoff]
            if len(_HOURLY_TIMES) < budget:
                _HOURLY_TIMES.append(now)
                return
            wait = _HOURLY_TIMES[0] + 3600.0 - now
        # Sleep in slices so a shutdown is not delayed by an hour-long wait.
        time.sleep(min(max(wait, 0.5), 30.0))


def note_rate_limit(response) -> None:
    """Record the platform's hourly request budget from response headers.

    Only the explicit ``*-Hour`` headers describe the shared hourly budget.
    Plain ``RateLimit-Limit`` / ``RateLimit-Remaining`` are per-endpoint,
    usually per-second limits (e.g. ``1`` request/second for data-fields), so
    treating them as hourly made every fast request look like a quota
    exhaustion.
    """
    global _LAST_RATE_LOG
    limit = response.headers.get("X-RateLimit-Limit-Hour")
    remaining = response.headers.get("X-RateLimit-Remaining-Hour")
    if limit is None or remaining is None:
        return
    try:
        limit_value = float(limit)
        remaining_value = float(remaining)
    except (TypeError, ValueError):
        return
    with _HOURLY_LOCK:
        _RATE_STATE["limit"] = limit_value
        _RATE_STATE["remaining"] = remaining_value
        reset = response.headers.get("RateLimit-Reset")
        if reset is not None:
            try:
                _RATE_STATE["reset"] = float(reset)
            except (TypeError, ValueError):
                pass
    if limit_value > 0 and remaining_value / limit_value <= 0.15:
        now = time.time()
        if now - _LAST_RATE_LOG >= 60:
            _LAST_RATE_LOG = now
            logger.warning(
                "Platform request budget low: %.0f/%.0f left this hour (reset in %ss)",
                remaining_value,
                limit_value,
                response.headers.get("RateLimit-Reset", "?"),
            )


def rate_limit_state() -> dict[str, float]:
    with _HOURLY_LOCK:
        return dict(_RATE_STATE)


_submit_lock = threading.Lock()
_last_submit_request = 0.0
_last_slot_release = 0.0


def note_simulation_slot_release() -> None:
    """Record that a platform concurrency slot was just freed.

    Called when a simulation completes or is canceled. The platform releases
    the slot asynchronously, so the next submission waits a short grace period
    before refilling the slot.
    """
    global _last_slot_release
    with _submit_lock:
        _last_slot_release = time.time()


def _wait_submit_gap(seconds: float, release_grace_seconds: float = 0.0) -> None:
    """Serialize simulation POSTs and pause after a slot is released.

    Two independent guards:
    * ``seconds``: minimum spacing between two POSTs (avoids bursts);
    * ``release_grace_seconds``: after a simulation finishes/cancels, wait this
      long before submitting a replacement (the platform frees the slot
      asynchronously).
    """
    global _last_submit_request
    if seconds <= 0 and release_grace_seconds <= 0:
        return
    with _submit_lock:
        now = time.time()
        wait = 0.0
        if seconds > 0:
            wait = max(wait, _last_submit_request + seconds - now)
        if release_grace_seconds > 0:
            wait = max(wait, _last_slot_release + release_grace_seconds - now)
        if wait > 0:
            time.sleep(wait)
        _last_submit_request = time.time()


def _wait_check_slot(rate_per_minute: float) -> None:
    """Global token spacing for the /check endpoint.

    Both the regular CheckWorker and the SuperAlpha check threads share this
    limiter, so the platform never sees more than the configured check rate.
    """
    global _last_check_request
    rate = max(1.0, float(rate_per_minute))
    interval = 60.0 / rate
    with _check_lock:
        now = time.time()
        wait = _last_check_request + interval - now
        if wait > 0:
            time.sleep(wait)
        _last_check_request = time.time()


_platform_429_lock = threading.Lock()


def _read_platform_429(path: Path) -> list[float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [float(item) for item in data if isinstance(item, (int, float))]


def record_platform_429(path: Path | None = None) -> None:
    """Record a platform 429 separately from LLM 429s.

    The LLM concurrency controller must never react to platform rate limits,
    so these timestamps live in their own file.
    """
    if path is None:
        return
    with _platform_429_lock:
        events = _read_platform_429(path)
        events.append(time.time())
        if len(events) > 2000:
            events = events[-1000:]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(events), encoding="utf-8")
        except OSError:
            logger.debug("Could not write platform 429 log", exc_info=True)


def recent_platform_429(window_seconds: float, path: Path | None = None) -> int:
    if path is None:
        return 0
    cutoff = time.time() - max(1.0, float(window_seconds))
    with _platform_429_lock:
        return sum(1 for timestamp in _read_platform_429(path) if timestamp >= cutoff)


class PlatformError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: str | None = None, url: str | None = None):
        self.status = status
        self.body = body
        self.url = url
        super().__init__(message)


def _retry_after_seconds(response: requests.Response, default: float) -> float:
    value = response.headers.get("Retry-After")
    if value is None:
        return default
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default


class PlatformClient:
    """A small, retrying BRAIN client.

    One instance per worker thread is recommended (requests.Session is not
    guaranteed to be thread-safe).
    """

    def __init__(
        self,
        base_url: str,
        credentials: Credentials,
        timeout: float = 30.0,
        max_retries: int = 5,
        correlation_rate_per_minute: float = 30.0,
        check_rate_per_minute: float = 20.0,
        cache_dir: Path | None = None,
        cache_ttl_seconds: float = 604800.0,
        submit_gap_seconds: float = 0.0,
        slot_release_grace_seconds: float = 0.0,
        max_requests_per_hour: float = 1500.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.correlation_rate_per_minute = correlation_rate_per_minute
        self.check_rate_per_minute = check_rate_per_minute
        self.cache_dir = cache_dir
        self.cache_ttl_seconds = cache_ttl_seconds
        self.submit_gap_seconds = max(0.0, float(submit_gap_seconds))
        self.slot_release_grace_seconds = max(0.0, float(slot_release_grace_seconds))
        self.max_requests_per_hour = max(60.0, float(max_requests_per_hour))
        self.platform_429_path = (
            cache_dir.parent / "platform_429.json" if cache_dir else None
        )
        self.auth = Authenticator(self.base_url, credentials, timeout=timeout)
        self.last_quota: dict[str, Any] | None = None

    @classmethod
    def from_config(cls, config: Config) -> "PlatformClient":
        credentials = load_credentials(config.credentials_path)
        return cls(
            base_url=config.base_url,
            credentials=credentials,
            timeout=float(config.get("platform.timeout_seconds", 30)),
            max_retries=int(config.get("platform.max_retries", 5)),
            correlation_rate_per_minute=float(config.get("platform.correlation_rate_per_minute", 30)),
            check_rate_per_minute=float(config.get("platform.check_rate_per_minute", 20)),
            cache_dir=config.data_dir / "cache",
            cache_ttl_seconds=float(config.get("platform.cache_ttl_seconds", 604800)),
            submit_gap_seconds=float(config.get("simulation.submit_gap_seconds", 0)),
            slot_release_grace_seconds=float(
                config.get("simulation.slot_release_grace_seconds", 0)
            ),
            max_requests_per_hour=float(
                config.get("platform.max_requests_per_hour", 1500)
            ),
        )

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return self.base_url + path

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        allow_reauth: bool = True,
    ) -> requests.Response:
        url = self._url(path)
        timeout = timeout or self.timeout
        attempt = 0
        reauthed = False

        while True:
            attempt += 1
            _hourly_slot(self.max_requests_per_hour)
            try:
                response = self.auth.session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    # (connect, read): a read timeout must exist explicitly,
                    # otherwise a stalled proxy socket can block a worker
                    # thread indefinitely.
                    timeout=(min(10.0, float(timeout)), float(timeout)),
                )
            except requests.RequestException as exc:
                if attempt > self.max_retries:
                    raise PlatformError(f"Request failed after {attempt} attempts: {exc}", url=url) from exc
                delay = backoff_delay(attempt)
                logger.warning("Network error on %s %s: %s; retrying in %.1fs", method, url, exc, delay)
                time.sleep(delay)
                continue

            note_rate_limit(response)

            if response.status_code == 401 and allow_reauth and not reauthed:
                reauthed = True
                logger.info("Session expired; re-authenticating")
                self.auth.login(force=True)
                continue

            if response.status_code == 429 or 500 <= response.status_code < 600:
                if response.status_code == 429 and attempt > 2:
                    # A slot/rate limit will not clear within one request; hand
                    # it back to the worker for a global cooldown instead of
                    # hammering the endpoint six times.
                    raise PlatformError(
                        f"HTTP 429 after {attempt} attempts: {response.text[:300]}",
                        status=response.status_code,
                        body=response.text,
                        url=url,
                    )
                if attempt > self.max_retries:
                    raise PlatformError(
                        f"HTTP {response.status_code} after {attempt} attempts: {response.text[:300]}",
                        status=response.status_code,
                        body=response.text,
                        url=url,
                    )
                delay = _retry_after_seconds(response, backoff_delay(attempt))
                if response.status_code == 429:
                    record_platform_429(self.platform_429_path)
                    delay = max(5.0, delay * random.uniform(0.8, 1.2))
                logger.warning(
                    "HTTP %s on %s %s; retrying in %.1fs",
                    response.status_code,
                    method,
                    url,
                    delay,
                )
                time.sleep(delay)
                continue

            if 200 <= response.status_code < 300:
                return response

            raise PlatformError(
                f"HTTP {response.status_code} on {method} {url}: {response.text[:500]}",
                status=response.status_code,
                body=response.text,
                url=url,
            )

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("POST", path, **kwargs)

    def get_json(
        self,
        path: str,
        *,
        poll_seconds: float = 5.0,
        max_wait: float = 300.0,
        **kwargs: Any,
    ) -> Any:
        """GET JSON, tolerating the platform's Retry-After/empty-body pattern."""
        deadline = time.time() + max_wait
        while True:
            response = self.get(path, **kwargs)
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    delay = float(retry_after)
                except (TypeError, ValueError):
                    delay = 0.0
                if delay > 0:
                    if time.time() > deadline:
                        raise PlatformError(f"Timed out waiting for JSON from {path}")
                    time.sleep(min(delay, poll_seconds * 4))
                    continue
            if not response.text.strip():
                if time.time() > deadline:
                    raise PlatformError(f"Empty JSON response from {path}")
                time.sleep(poll_seconds)
                continue
            return response.json()

    def ensure_authenticated(self) -> None:
        self.auth.ensure_authenticated()

    # --- Platform endpoints -------------------------------------------------

    def get_self(self) -> dict[str, Any]:
        self.ensure_authenticated()
        return self.get_json("/users/self")

    def create_simulation(self, payload: Any) -> str:
        """Submit one or more simulations. Returns the Location header."""
        self.ensure_authenticated()
        _wait_submit_gap(self.submit_gap_seconds, self.slot_release_grace_seconds)
        response = self.post("/simulations", json_body=payload)
        location = response.headers.get("Location")
        self.last_quota = {
            "limit": response.headers.get("X-Ratelimit-Limit"),
            "remaining": response.headers.get("X-Ratelimit-Remaining"),
            "reset": response.headers.get("X-Ratelimit-Reset"),
        }
        logger.info(
            "Simulation quota: limit=%s remaining=%s reset=%ss",
            self.last_quota.get("limit"),
            self.last_quota.get("remaining"),
            self.last_quota.get("reset"),
        )
        if not location:
            raise PlatformError("Simulation response has no Location header", status=response.status_code, body=response.text)
        return location

    def get_simulation(self, location: str) -> requests.Response:
        return self.get(location)

    def cancel_simulation(self, location: str) -> bool:
        """Best-effort cancel for a stuck simulation."""
        self.ensure_authenticated()
        try:
            response = self.request_once("DELETE", location)
        except requests.RequestException:
            return False
        if response.status_code in {200, 202, 204, 404}:
            logger.info("Canceled simulation %s (HTTP %s)", location, response.status_code)
            note_simulation_slot_release()
            return True
        logger.warning(
            "Could not cancel simulation %s (HTTP %s): %s",
            location,
            response.status_code,
            response.text[:200],
        )
        return False

    def _get_once(self, path: str) -> dict[str, Any] | None:
        """Single non-blocking JSON attempt; None means retry later."""
        self.ensure_authenticated()
        url = self._url(path)
        try:
            response = self.request_once("GET", url)
        except requests.RequestException:
            return None
        if response.status_code == 401:
            self.auth.login(force=True)
            return None
        if response.status_code == 429 or 500 <= response.status_code < 600:
            if response.status_code == 429:
                record_platform_429(self.platform_429_path)
            return None
        if response.status_code != 200:
            raise PlatformError(
                f"HTTP {response.status_code} on {path}: {response.text[:300]}",
                status=response.status_code,
                body=response.text,
                url=url,
            )
        retry_after = response.headers.get("Retry-After")
        if retry_after and float(retry_after) > 0:
            return None
        if not response.text.strip():
            return None
        return response.json()

    def request_once(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """One raw request that still respects the global hourly budget.

        Some endpoints (recordsets, correlations, checks, SuperAlpha) are
        polled with their own retry logic instead of ``request()``. They must
        still draw from the same per-hour platform budget, otherwise a large
        check queue silently starves simulations.
        """
        _hourly_slot(self.max_requests_per_hour)
        kwargs.setdefault("timeout", self.timeout)
        response = self.auth.session.request(method, url, **kwargs)
        note_rate_limit(response)
        return response

    def get_alpha(self, alpha_id: str) -> dict[str, Any]:
        self.ensure_authenticated()
        return self.get_json(f"/alphas/{alpha_id}")

    def get_alpha_once(self, alpha_id: str) -> dict[str, Any] | None:
        return self._get_once(f"/alphas/{alpha_id}")

    def get_alpha_check(self, alpha_id: str) -> dict[str, Any]:
        self.ensure_authenticated()
        _wait_check_slot(self.check_rate_per_minute)
        return self.get_json(f"/alphas/{alpha_id}/check")

    def get_alpha_check_once(self, alpha_id: str) -> dict[str, Any] | None:
        _wait_check_slot(self.check_rate_per_minute)
        return self._get_once(f"/alphas/{alpha_id}/check")

    def get_correlation(self, alpha_id: str, kind: str, *, poll_seconds: float = 5.0, max_wait: float = 90.0) -> dict[str, Any]:
        if kind not in {"self", "prod"}:
            raise ValueError("kind must be 'self' or 'prod'")
        self.ensure_authenticated()
        deadline = time.time() + max_wait
        url = self._url(f"/alphas/{alpha_id}/correlations/{kind}")
        attempts = 0
        while True:
            _wait_correlation_slot(self.correlation_rate_per_minute)
            attempts += 1
            try:
                response = self.request_once("GET", url)
            except requests.RequestException as exc:
                if time.time() > deadline:
                    raise PlatformError(f"Correlation request failed for {alpha_id} ({kind}): {exc}") from exc
                time.sleep(poll_seconds)
                continue
            if response.status_code == 401:
                self.auth.login(force=True)
                continue
            if response.status_code == 429 or 500 <= response.status_code < 600:
                if response.status_code == 429:
                    record_platform_429(self.platform_429_path)
                if time.time() > deadline:
                    raise PlatformError(f"Correlation rate-limited out for {alpha_id} ({kind})")
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else 5.0
                except (TypeError, ValueError):
                    delay = 5.0
                delay = min(delay, 60.0) * random.uniform(0.8, 1.2)
                if time.time() + delay > deadline:
                    raise PlatformError(f"Correlation wait would exceed deadline for {alpha_id} ({kind})")
                logger.warning(
                    "Correlation %s HTTP %s for %s; sleeping %.1fs",
                    kind,
                    response.status_code,
                    alpha_id,
                    delay,
                )
                time.sleep(delay)
                continue
            if response.status_code != 200:
                raise PlatformError(
                    f"HTTP {response.status_code} on correlation {alpha_id} ({kind}): {response.text[:300]}",
                    status=response.status_code,
                    body=response.text,
                    url=url,
                )
            retry_after = response.headers.get("Retry-After")
            if retry_after and float(retry_after) > 0:
                if time.time() > deadline:
                    raise PlatformError(f"Correlation timed out for {alpha_id} ({kind})")
                delay = min(float(retry_after), poll_seconds * 4)
                logger.info("Correlation %s for %s not ready; sleeping %.1fs", kind, alpha_id, delay)
                time.sleep(delay)
                continue
            if not response.text.strip():
                if time.time() > deadline:
                    raise PlatformError(f"Empty correlation response for {alpha_id} ({kind})")
                logger.info("Correlation %s for %s empty; retrying", kind, alpha_id)
                time.sleep(poll_seconds)
                continue
            return response.json()

    def get_correlation_once(self, alpha_id: str, kind: str) -> dict[str, Any] | None:
        """One non-blocking correlation attempt.

        Returns None when the platform is still computing it (Retry-After),
        rate-limited, or temporarily unavailable. The check worker will
        requeue the job instead of blocking a worker thread.
        """
        if kind not in {"self", "prod"}:
            raise ValueError("kind must be 'self' or 'prod'")
        self.ensure_authenticated()
        url = self._url(f"/alphas/{alpha_id}/correlations/{kind}")
        _wait_correlation_slot(self.correlation_rate_per_minute)
        try:
            response = self.request_once("GET", url)
        except requests.RequestException:
            return None
        if response.status_code == 401:
            self.auth.login(force=True)
            return None
        if response.status_code == 429 or 500 <= response.status_code < 600:
            if response.status_code == 429:
                record_platform_429(self.platform_429_path)
            return None
        if response.status_code != 200:
            raise PlatformError(
                f"HTTP {response.status_code} on correlation {alpha_id} ({kind}): {response.text[:300]}",
                status=response.status_code,
                body=response.text,
                url=url,
            )
        retry_after = response.headers.get("Retry-After")
        if retry_after and float(retry_after) > 0:
            return None
        if not response.text.strip():
            return None
        return response.json()

    def patch_alpha_properties(
        self,
        alpha_id: str,
        *,
        description: str | None = None,
        tags: list[str] | None = None,
        name: str | None = None,
        color: str | None = None,
    ) -> requests.Response:
        self.ensure_authenticated()
        payload: dict[str, Any] = {"regular": {"description": description}}
        if tags is not None:
            # Only touch tags when the caller explicitly provides them; a
            # description-only PATCH must not clear PowerPoolSelected.
            payload["tags"] = tags
        if name is not None:
            payload["name"] = name
        if color is not None:
            payload["color"] = color
        return self.request("PATCH", f"/alphas/{alpha_id}", json_body=payload)

    def submit_alpha(self, alpha_id: str) -> requests.Response:
        self.ensure_authenticated()
        return self.post(f"/alphas/{alpha_id}/submit")

    def get_platform_setting_options(self) -> dict[str, Any]:
        key = "platform_setting_options.json"
        cached = read_cache(self.cache_dir, key, min(self.cache_ttl_seconds, 86400))
        if cached is not None:
            return cached
        self.ensure_authenticated()
        response = self.auth.session.options(f"{self.base_url}/simulations", timeout=self.timeout)
        if response.status_code != 200:
            raise PlatformError(
                f"HTTP {response.status_code} on OPTIONS /simulations: {response.text[:300]}",
                status=response.status_code,
                body=response.text,
            )
        data = response.json()
        write_cache(self.cache_dir, key, data)
        return data

    def get_datasets(self, instrument_type: str = "EQUITY", region: str = "USA", delay: int = 1, universe: str = "TOP3000", theme: str = "false") -> dict[str, Any]:
        key = cache_key("datasets", instrument_type, region, delay, universe, theme) + ".json"
        cached = read_cache(self.cache_dir, key, min(self.cache_ttl_seconds, 86400))
        if cached is not None:
            return cached
        self.ensure_authenticated()
        data = self.get_json(
            "/data-sets",
            params={
                "instrumentType": instrument_type,
                "region": region,
                "delay": delay,
                "universe": universe,
                "theme": theme,
            },
        )
        write_cache(self.cache_dir, key, data)
        return data

    def get_datafields(
        self,
        instrument_type: str = "EQUITY",
        region: str = "USA",
        delay: int = 1,
        universe: str = "TOP3000",
        dataset_id: str | None = None,
        data_type: str = "",
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        self.ensure_authenticated()
        params: dict[str, Any] = {
            "instrumentType": instrument_type,
            "region": region,
            "delay": delay,
            "universe": universe,
            "limit": limit,
            "offset": offset,
        }
        if dataset_id:
            params["dataset.id"] = dataset_id
        if data_type:
            params["type"] = data_type
        if search:
            params["search"] = search
        key = cache_key(
            "fields",
            instrument_type,
            region,
            delay,
            universe,
            dataset_id,
            data_type,
            search,
            limit,
            offset,
        ) + ".json"
        cached = read_cache(self.cache_dir, key, self.cache_ttl_seconds)
        if cached is not None:
            return cached
        _wait_datafield_slot()
        data = self.get_json("/data-fields", params=params)
        write_cache(self.cache_dir, key, data)
        return data

    def _list_alphas(self, params: dict[str, Any], max_pages: int = 5) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        offset = 0
        for _ in range(max_pages):
            payload = self.get_json(
                "/users/self/alphas",
                params={**params, "limit": 100, "offset": offset},
            )
            batch = payload.get("results") or []
            results.extend(batch)
            if len(batch) < 100:
                break
            offset += 100
        return results

    def get_submitted_alphas(self) -> list[dict[str, Any]]:
        """Submitted alphas that make up the self-correlation pool.

        The endpoint has no reliable "submitted" filter, so combine ACTIVE
        alphas with the PowerPoolSelected tag and keep only rows that actually
        have a dateSubmitted.
        """
        self.ensure_authenticated()
        seen: dict[str, dict[str, Any]] = {}
        for params in ({"status": "ACTIVE"}, {"tag": "PowerPoolSelected"}):
            try:
                for alpha in self._list_alphas(params):
                    alpha_id = str(alpha.get("id") or "")
                    if not alpha_id:
                        continue
                    submitted = bool(alpha.get("dateSubmitted")) or str(
                        alpha.get("status") or ""
                    ).upper() in {"ACTIVE", "OS", "SUBMITTED"}
                    if submitted:
                        seen[alpha_id] = alpha
            except Exception as exc:  # noqa: BLE001
                logger.warning("Submitted alpha listing failed: %s", exc)
        return list(seen.values())

    def get_operators(self, force: bool = False) -> list[dict[str, Any]]:
        key = "operators.json"
        if not force:
            # Operators are static; the downloaded catalog is authoritative
            # until an operator explicitly refreshes it with force=True.
            cached = read_cache(self.cache_dir, key, 10 * 365 * 86400)
            if cached is not None:
                return cached
        self.ensure_authenticated()
        data = self.get_json("/operators")
        write_cache(self.cache_dir, key, data)
        return data
