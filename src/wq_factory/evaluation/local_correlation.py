"""Local self / Power Pool correlation from platform PnL recordsets.

Adapted from the forum code "本地0误差计算自相关性" and the PPA variant
that identifies Power Pool alphas from ``classifications`` instead of the
``PowerPoolSelected`` tag.

The platform computes correlations on daily PnL changes over the last four
years. We reproduce that with a small pickle cache:

* OS alphas and their PnL are refreshed incrementally (default once a day);
* Power Pool alphas are detected from
  ``POWER_POOL:POWER_POOL_ELIGIBLE`` / ``Power Pool Alpha`` classifications;
* a candidate's max correlation is computed against the matching region pool.

The prefilter fails open: if the PnL endpoint is unavailable or too few
overlapping days exist, the caller proceeds with the platform check.
"""

from __future__ import annotations

import pickle
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

from ..config import Config
from ..logging import get_logger
from ..platform.client import PlatformClient
from ..utils.time import parse_iso, utc_now, utc_now_iso

logger = get_logger("evaluation.local_correlation")

CACHE_VERSION = 1
MIN_OVERLAP_DAYS = 60
LOOKBACK_YEARS = 4

_CACHE_LOCK = threading.Lock()


def _cache_path(config: Config) -> Path:
    return config.data_dir / "cache" / "local_correlation.pkl"


def _load_cache(config: Config) -> dict[str, Any]:
    path = _cache_path(config)
    if not path.exists():
        return {}
    try:
        with path.open("rb") as handle:
            data = pickle.load(handle)
    except (OSError, pickle.PickleError, EOFError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        return {}
    return data


def _save_cache(config: Config, data: dict[str, Any]) -> None:
    path = _cache_path(config)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("wb") as handle:
            pickle.dump(data, handle, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(path)
    except OSError:
        logger.debug("Could not write local correlation cache", exc_info=True)


def is_power_pool_alpha(alpha: dict[str, Any]) -> bool:
    for classification in alpha.get("classifications") or []:
        cid = str(classification.get("id") or "").upper()
        cname = str(classification.get("name") or "").upper()
        if cid == "POWER_POOL:POWER_POOL_ELIGIBLE" or cname == "POWER POOL ALPHA":
            return True
    tags = {str(tag) for tag in (alpha.get("tags") or [])}
    return "PowerPoolSelected" in tags


def _pnl_series(
    client: PlatformClient, alpha_id: str, *, max_wait: float = 30.0
) -> dict[str, float]:
    """Fetch a PnL recordset without honouring long Retry-After windows.

    The endpoint can answer 429 with an 18-minute Retry-After after a bulk
    refresh. For a prefilter it is better to skip this attempt and retry on
    the next background cycle than to block a scheduler tick.
    """
    try:
        response = client.auth.session.get(
            client._url(f"/alphas/{alpha_id}/recordsets/pnl"), timeout=max_wait
        )
    except Exception:  # noqa: BLE001
        return {}
    if response.status_code != 200 or not response.text.strip():
        return {}
    try:
        payload = response.json()
    except ValueError:
        return {}
    properties = [
        str(item.get("name") or "")
        for item in (payload.get("schema") or {}).get("properties") or []
    ]
    date_index = properties.index("date") if "date" in properties else 0
    pnl_index = properties.index("pnl") if "pnl" in properties else 1
    series: dict[str, float] = {}
    for row in payload.get("records") or []:
        try:
            series[str(row[date_index])[:10]] = float(row[pnl_index])
        except (IndexError, TypeError, ValueError):
            continue
    return series


def _returns(pnl: dict[str, float]) -> dict[str, float]:
    dates = sorted(pnl)
    return {
        current: pnl[current] - pnl[previous]
        for previous, current in zip(dates, dates[1:])
    }


def _cutoff_date(max_date: str) -> str:
    try:
        value = datetime.fromisoformat(max_date)
    except ValueError:
        return max_date
    return (value - timedelta(days=365 * LOOKBACK_YEARS)).strftime("%Y-%m-%d")


def correlation(left: dict[str, float], right: dict[str, float]) -> float | None:
    common = sorted(set(left) & set(right))
    if len(common) < MIN_OVERLAP_DAYS:
        return None
    cutoff = _cutoff_date(common[-1])
    common = [date for date in common if date > cutoff]
    if len(common) < MIN_OVERLAP_DAYS:
        return None
    x = np.asarray([left[date] for date in common], dtype=float)
    y = np.asarray([right[date] for date in common], dtype=float)
    if float(np.std(x)) == 0.0 or float(np.std(y)) == 0.0:
        return 0.0
    return float(np.corrcoef(x, y)[0, 1])


def _fetch_os_alphas(client: PlatformClient) -> list[dict[str, Any]]:
    alphas: list[dict[str, Any]] = []
    offset = 0
    while True:
        payload = client.get_json(
            "/users/self/alphas",
            params={
                "stage": "OS",
                "limit": 100,
                "offset": offset,
                "order": "-dateSubmitted",
            },
            poll_seconds=3.0,
            max_wait=180.0,
        )
        batch = payload.get("results") or []
        alphas.extend(batch)
        if len(batch) < 100:
            break
        offset += 100
        if offset > 5000:
            break
    return [
        alpha
        for alpha in alphas
        if alpha.get("id")
        and (
            alpha.get("dateSubmitted")
            or str(alpha.get("stage") or "").upper() == "OS"
        )
    ]


def refresh(config: Config, client: PlatformClient | None = None, *, force: bool = False) -> dict[str, Any]:
    """Refresh the OS alpha list and PnL cache incrementally."""
    refresh_hours = float(config.get("checks.local_corr_refresh_hours", 24))
    with _CACHE_LOCK:
        cache = _load_cache(config)
        refreshed = parse_iso(cache.get("refreshed_at"))
        if (
            not force
            and cache.get("alphas")
            and refreshed is not None
            and (utc_now() - refreshed).total_seconds() < refresh_hours * 3600
        ):
            return cache
        client = client or PlatformClient.from_config(config)
        client.ensure_authenticated()
        alphas = {
            str(item["id"]): {
                "region": str((item.get("settings") or {}).get("region") or "").upper(),
                "pp": is_power_pool_alpha(item),
            }
            for item in _fetch_os_alphas(client)
        }
        pnls: dict[str, dict[str, float]] = dict(cache.get("pnls") or {})
        missing = [alpha_id for alpha_id in alphas if alpha_id not in pnls]
        max_fetch = int(config.get("checks.local_corr_max_fetch", 100))
        missing = missing[:max_fetch]
        fetched = 0
        thread_local = threading.local()

        def fetch(alpha_id: str) -> tuple[str, dict[str, float]]:
            thread_client = getattr(thread_local, "client", None)
            if thread_client is None:
                thread_client = PlatformClient.from_config(config)
                thread_client.ensure_authenticated()
                thread_local.client = thread_client
            try:
                return alpha_id, _pnl_series(thread_client, alpha_id, max_wait=30.0)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Local correlation PnL fetch failed for %s: %s", alpha_id, exc)
                return alpha_id, {}

        if missing:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=3) as pool:
                for alpha_id, series in pool.map(fetch, missing):
                    if series:
                        pnls[alpha_id] = series
                        fetched += 1
        # Drop PnL for alphas that are no longer in the submitted pool.
        pnls = {alpha_id: series for alpha_id, series in pnls.items() if alpha_id in alphas}
        data = {
            "version": CACHE_VERSION,
            "refreshed_at": utc_now_iso(),
            "alphas": alphas,
            "pnls": pnls,
        }
        _save_cache(config, data)
        logger.info(
            "Local correlation cache: %s submitted alphas, %s PnL series (+%s fetched)",
            len(alphas),
            len(pnls),
            fetched,
        )
        return data


def _candidate_pnl(config: Config, client: PlatformClient, cache: dict[str, Any], alpha_id: str) -> dict[str, float] | None:
    pnls = cache.setdefault("pnls", {})
    if alpha_id in pnls:
        return pnls[alpha_id]
    try:
        series = _pnl_series(client, alpha_id, max_wait=20.0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Candidate PnL fetch failed for %s: %s", alpha_id, exc)
        return None
    if series:
        pnls[alpha_id] = series
    return series or None


def correlations_for(
    config: Config,
    platform_alpha_id: str,
    *,
    region: str | None = None,
    client: PlatformClient | None = None,
    refresh_cache: bool = False,
    allow_fetch: bool = False,
) -> dict[str, Any]:
    """Return max local self / Power Pool correlation for one candidate."""
    client = client or PlatformClient.from_config(config)
    cache = refresh(config, client) if refresh_cache else _load_cache(config)
    if not cache.get("alphas"):
        return {"self_max": None, "pp_max": None, "self_count": 0, "pp_count": 0}
    if allow_fetch:
        candidate_pnl = _candidate_pnl(config, client, cache, platform_alpha_id)
    else:
        candidate_pnl = (cache.get("pnls") or {}).get(platform_alpha_id)
    if not candidate_pnl:
        return {"self_max": None, "pp_max": None, "self_count": 0, "pp_count": 0}
    returns = _returns(candidate_pnl)
    target_region = str(region or "").upper()
    alphas = cache.get("alphas") or {}
    pnls = cache.get("pnls") or {}
    self_values: list[float] = []
    pp_values: list[float] = []
    for alpha_id, meta in alphas.items():
        if alpha_id == platform_alpha_id:
            continue
        if target_region and str(meta.get("region") or "").upper() != target_region:
            continue
        peer = pnls.get(alpha_id)
        if not peer:
            continue
        value = correlation(returns, _returns(peer))
        if value is None:
            continue
        if meta.get("pp"):
            pp_values.append(value)
        else:
            self_values.append(value)
    _save_cache(config, cache)
    return {
        "self_max": max(self_values) if self_values else None,
        "pp_max": max(pp_values) if pp_values else None,
        "self_count": len(self_values),
        "pp_count": len(pp_values),
        "region": target_region,
    }


def prefetch_candidates(
    config: Config,
    alpha_ids: list[str],
    *,
    client: PlatformClient | None = None,
    limit: int = 5,
) -> int:
    """Cache candidate PnLs in the background so the tick never fetches them."""
    cache = _load_cache(config)
    pnls = cache.setdefault("pnls", {})
    client = client or PlatformClient.from_config(config)
    client.ensure_authenticated()
    added = 0
    empty = 0
    for alpha_id in list(dict.fromkeys(alpha_ids))[: max(1, limit)]:
        if alpha_id in pnls:
            continue
        series = _pnl_series(client, alpha_id, max_wait=20.0)
        if not series:
            empty += 1
            if empty >= 2:
                break
            continue
        pnls[alpha_id] = series
        added += 1
    if added:
        _save_cache(config, cache)
    return added
