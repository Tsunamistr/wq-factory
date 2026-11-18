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

import json
import pickle
import time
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
_PNL_LOCK = threading.Lock()
_PNL_COOLDOWN_UNTIL = 0.0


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


def _pnl_dir(config: Config) -> Path:
    return config.data_dir / "pnl"


def save_pnl_record(
    config: Config,
    platform_alpha_id: str,
    series: dict[str, float],
    *,
    region: str = "",
    pp: bool = False,
) -> None:
    """Persist one submitted alpha's PnL for long-term local use."""
    if not platform_alpha_id or not series:
        return
    path = _pnl_dir(config) / f"{platform_alpha_id}.json"
    payload = {
        "platform_alpha_id": platform_alpha_id,
        "region": str(region or "").upper(),
        "pp": bool(pp),
        "saved_at": utc_now_iso(),
        "pnl": series,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.debug("Could not save PnL for %s", platform_alpha_id, exc_info=True)


def load_saved_pnls(config: Config) -> dict[str, dict[str, Any]]:
    directory = _pnl_dir(config)
    saved: dict[str, dict[str, Any]] = {}
    if not directory.exists():
        return saved
    for path in directory.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        alpha_id = str(payload.get("platform_alpha_id") or path.stem)
        pnl = payload.get("pnl") or {}
        if not isinstance(pnl, dict) or not pnl:
            continue
        saved[alpha_id] = {
            "region": str(payload.get("region") or "").upper(),
            "pp": bool(payload.get("pp")),
            "pnl": {str(date): float(value) for date, value in pnl.items()},
        }
    return saved


def save_submitted_pnl(
    config: Config,
    platform_alpha_id: str,
    alpha_details: dict[str, Any] | None = None,
    *,
    client: PlatformClient | None = None,
) -> bool:
    """Fetch and persist the PnL of an alpha that just entered OS."""
    client = client or PlatformClient.from_config(config)
    client.ensure_authenticated()
    details = alpha_details or {}
    if not details:
        try:
            details = client.get_alpha(platform_alpha_id) or {}
        except Exception:  # noqa: BLE001
            details = {}
    series = _pnl_series(client, platform_alpha_id, max_wait=20.0)
    if not series:
        logger.warning("Could not fetch PnL for submitted alpha %s", platform_alpha_id)
        return False
    settings = details.get("settings") or {}
    save_pnl_record(
        config,
        platform_alpha_id,
        series,
        region=str(settings.get("region") or ""),
        pp=is_power_pool_alpha(details),
    )
    logger.info(
        "Saved submitted PnL for %s (%s rows)", platform_alpha_id, len(series)
    )
    return True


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
    client.ensure_authenticated()
    global _PNL_COOLDOWN_UNTIL
    for _attempt in range(4):
        with _PNL_LOCK:
            if time.time() < _PNL_COOLDOWN_UNTIL:
                return {}
        try:
            response = client.request_once(
                "GET",
                client._url(f"/alphas/{alpha_id}/recordsets/pnl"),
                timeout=max_wait,
            )
        except Exception:  # noqa: BLE001
            return {}
        if response.status_code == 429:
            try:
                retry_after = float(response.headers.get("Retry-After") or 60)
            except (TypeError, ValueError):
                retry_after = 60.0
            with _PNL_LOCK:
                _PNL_COOLDOWN_UNTIL = max(
                    _PNL_COOLDOWN_UNTIL,
                    time.time() + min(max(retry_after, 60.0), 3600.0),
                )
            return {}
        if response.status_code == 200 and response.text.strip():
            break
        retry_after = response.headers.get("Retry-After")
        if response.status_code == 200 and retry_after is not None:
            try:
                delay = float(retry_after)
            except (TypeError, ValueError):
                delay = 1.0
            if delay > 15:
                with _PNL_LOCK:
                    _PNL_COOLDOWN_UNTIL = max(
                        _PNL_COOLDOWN_UNTIL, time.time() + min(delay, 3600.0)
                    )
                return {}
            time.sleep(min(max(delay, 0.5), 5.0))
            continue
        return {}
    else:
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
        saved = load_saved_pnls(config)
        for alpha_id in alphas:
            if alpha_id not in pnls and alpha_id in saved:
                pnls[alpha_id] = saved[alpha_id]["pnl"]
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
                        meta = alphas.get(alpha_id) or {}
                        save_pnl_record(
                            config,
                            alpha_id,
                            series,
                            region=str(meta.get("region") or ""),
                            pp=bool(meta.get("pp")),
                        )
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
    client.ensure_authenticated()
    cache = refresh(config, client) if refresh_cache else _load_cache(config)
    if not cache.get("alphas"):
        return {"self_max": None, "pp_max": None, "self_count": 0, "pp_count": 0, "candidate": False}
    if allow_fetch:
        candidate_pnl = _candidate_pnl(config, client, cache, platform_alpha_id)
    else:
        candidate_pnl = (cache.get("pnls") or {}).get(platform_alpha_id)
    if not candidate_pnl:
        return {"self_max": None, "pp_max": None, "self_count": 0, "pp_count": 0, "candidate": False}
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
        "candidate": True,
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


def pnl_quality(series: dict[str, float], *, thresholds: dict[str, float] | None = None) -> dict[str, Any]:
    """Detect curves whose headline metrics are driven by a short burst.

    Returns concentration metrics plus a ``spike`` flag. The default rule is
    intentionally conservative: a curve is flagged when one short window
    dominates the total PnL, or when removing the best 5% of days destroys the
    Sharpe.
    """
    limits = {
        "top5_share": 1.30,
        "best_month_share": 0.50,
        "best_20d_share": 0.50,
        "best_year_share": 0.60,
        "sharpe_ex_top5": 0.50,
        "min_sharpe": 1.20,
    }
    limits.update(thresholds or {})
    dates = sorted(series)
    values = [series[date] for date in dates]
    if len(values) < 120:
        return {"spike": False, "reason": "too few days", "days": len(values)}
    total = values[-1] - values[0]
    rets = [values[index] - values[index - 1] for index in range(1, len(values))]
    if total <= 0:
        return {"spike": False, "reason": "non-positive pnl", "days": len(values), "total": total}
    positive = sorted((ret for ret in rets if ret > 0), reverse=True)
    top_count = max(1, int(len(positive) * 0.05))
    top5_share = sum(positive[:top_count]) / total
    monthly: dict[str, float] = {}
    yearly: dict[str, float] = {}
    for date, ret in zip(dates[1:], rets):
        monthly[date[:7]] = monthly.get(date[:7], 0.0) + ret
        yearly[date[:4]] = yearly.get(date[:4], 0.0) + ret
    best_month_share = max(monthly.values()) / total if monthly else 0.0
    best_year_share = max(yearly.values()) / total if yearly else 0.0
    best_20d = max(
        (sum(rets[index : index + 20]) for index in range(0, max(1, len(rets) - 20))),
        default=0.0,
    )
    best_20d_share = best_20d / total
    cutoff = positive[top_count - 1] if positive else 0.0
    kept = [ret for ret in rets if ret < cutoff]
    kept_mean = float(np.mean(kept)) if kept else 0.0
    kept_std = float(np.std(kept)) if kept else 0.0
    sharpe_ex = kept_mean / kept_std * (252 ** 0.5) if kept_std else 0.0
    mean = float(np.mean(rets))
    std = float(np.std(rets))
    sharpe = mean / std * (252 ** 0.5) if std else 0.0
    # Largest 60-day burst and how flat the two years before it were.
    best_60d = 0.0
    best_60d_end = 0
    for index in range(0, max(1, len(rets) - 60)):
        value = sum(rets[index : index + 60])
        if value > best_60d:
            best_60d = value
            best_60d_end = index
    prior = sum(rets[max(0, best_60d_end - 504) : best_60d_end])
    prior_share = abs(prior) / total if total else 0.0
    best_60d_share = best_60d / total if total else 0.0
    flat_then_jump = best_60d_share >= 0.50 and prior_share <= 0.15
    reasons = []
    if top5_share >= limits["top5_share"]:
        reasons.append(f"top5 days {top5_share:.2f} of PnL")
    if best_month_share >= limits["best_month_share"]:
        reasons.append(f"best month {best_month_share:.2f}")
    if best_20d_share >= limits["best_20d_share"]:
        reasons.append(f"best 20d {best_20d_share:.2f}")
    if len(yearly) >= 3 and best_year_share >= limits["best_year_share"]:
        reasons.append(f"best year {best_year_share:.2f}")
    if flat_then_jump:
        reasons.append(f"flat then jump: 60d {best_60d_share:.2f}, prior {prior_share:.2f}")
    if sharpe >= limits["min_sharpe"] and sharpe_ex < limits["sharpe_ex_top5"]:
        reasons.append(f"sharpe {sharpe:.2f} -> {sharpe_ex:.2f} without top 5%")
    return {
        "spike": bool(reasons),
        "reason": "; ".join(reasons),
        "days": len(values),
        "total": total,
        "sharpe": round(sharpe, 3),
        "sharpe_ex_top5": round(sharpe_ex, 3),
        "top5_share": round(top5_share, 3),
        "best_month_share": round(best_month_share, 3),
        "best_20d_share": round(best_20d_share, 3),
        "best_year_share": round(best_year_share, 3),
        "best_60d_share": round(best_60d_share, 3),
        "prior_2y_share": round(prior_share, 3),
        "flat_then_jump": flat_then_jump,
    }


def quality_for(
    config: Config,
    platform_alpha_id: str,
    *,
    client: PlatformClient | None = None,
    allow_fetch: bool = False,
) -> dict[str, Any] | None:
    cache = _load_cache(config)
    series = (cache.get("pnls") or {}).get(platform_alpha_id)
    if series is None and allow_fetch:
        client = client or PlatformClient.from_config(config)
        client.ensure_authenticated()
        series = _candidate_pnl(config, client, cache, platform_alpha_id)
    if not series:
        return None
    thresholds = {
        "top5_share": float(config.get("checks.pnl_top5_share_max", 0.85)),
        "best_month_share": float(config.get("checks.pnl_best_month_share_max", 0.50)),
        "best_20d_share": float(config.get("checks.pnl_best_20d_share_max", 0.50)),
        "best_year_share": float(config.get("checks.pnl_best_year_share_max", 0.60)),
        "sharpe_ex_top5": float(config.get("checks.pnl_sharpe_ex_top5_min", 0.50)),
        "min_sharpe": float(config.get("checks.pnl_min_sharpe", 1.20)),
    }
    return pnl_quality(series, thresholds=thresholds)


def record_local_check(
    config: Config,
    alpha_id: str,
    *,
    passed: bool,
    reason: str = "",
    sc: float | None = None,
    pp: float | None = None,
    pnl_spike: bool | None = None,
) -> None:
    """Persist the local PnL/SC gate result for the dashboard check pool."""
    from ..db.connection import transaction

    spike = None if pnl_spike is None else (1 if pnl_spike else 0)
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO local_checks(
                alpha_id, passed, reason, sc_value, pp_value, pnl_spike, checked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(alpha_id) DO UPDATE SET
                passed = excluded.passed,
                reason = excluded.reason,
                sc_value = excluded.sc_value,
                pp_value = excluded.pp_value,
                pnl_spike = excluded.pnl_spike,
                checked_at = excluded.checked_at
            """,
            (
                alpha_id,
                1 if passed else 0,
                (reason or "")[:500],
                sc,
                pp,
                spike,
                now,
            ),
        )
