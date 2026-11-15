"""Osmosis allocation maintenance.

Osmosis is the platform's portfolio-of-your-own-alphas scheme behind the
quality multiplier of the daily base payment. The rules that matter here:

* a **scope** is ``region x delay``;
* every configured scope must hold **exactly 100,000 points** spread over
  **at least 10 alphas**, otherwise the Daily Osmosis Rank is blank and the
  multiplier stays at 1.0;
* at least **3 scopes** must be configured;
* the configuration is snapshotted **Sunday 23:59 EST** and used one week
  later, so one weekly maintenance run is enough;
* only ``POWER_POOL_ELIGIBLE`` alphas and ``SuperAlpha``s accept points - the
  platform answers ``400 Bad Request`` for a plain ``REGULAR:REGULAR`` alpha.

The maintenance keeps the configuration valid with as little churn as
possible: a valid scope is left alone, a scope that lost an alpha (retired,
removed, newly ineligible) is re-weighted and topped up, and only a couple of
discretionary swaps are allowed per run.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from ..config import Config
from ..logging import get_logger
from ..notifications import alert
from ..platform.client import PlatformClient, PlatformError
from ..utils.json import dumps, loads
from ..utils.time import date_local, local_now, parse_iso, utc_now, utc_now_iso

logger = get_logger("osmosis")

SCOPE_POINTS = 100_000
MIN_ALPHAS = 10
MIN_SCOPES = 3

_GATE_FIELDS = {
    "close", "volume", "returns", "cap", "sector", "industry", "subindustry",
    "exchange", "country", "vwap", "high", "low", "open", "adv20", "market",
    "densify", "range", "ts_step", "long_count", "short_count", "assets",
    "signed_power", "group_rank", "group_zscore", "group_scale", "normalize",
    "winsorize", "trade_when", "ts_backfill", "group_neutralize", "ts_corr",
    "ts_std_dev", "ts_regression", "ts_arg_max", "ts_arg_min", "zscore", "rank",
    "scale", "truncate", "ts_mean", "ts_sum", "ts_product", "ts_delta",
}
_FIELD_PREFIX = re.compile(
    r"^(anl|fnd|pv|rsk|mdl|nws|brk|imb|mcr|ern|oth|cmp|iv|sta|src|sent|news)\d*_"
)
_FUNDAMENTAL = re.compile(
    r"^(liabilities|debt|equity|eps|capex|enterprise_value|sales|revenue|income|cash|inventory)"
)
_IDENTIFIER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")


# --- configuration ----------------------------------------------------------


def _cfg(config: Config, key: str, default: Any) -> Any:
    return config.get(f"osmosis.{key}", default)


def _state_path(config: Config) -> Path:
    return config.data_dir / "osmosis_state.json"


def _cache_path(config: Config) -> Path:
    return config.data_dir / "osmosis_os_cache.json"


def load_state(config: Config) -> dict[str, Any]:
    path = _state_path(config)
    if not path.exists():
        return {}
    try:
        return loads(path.read_text(encoding="utf-8"), {}) or {}
    except ValueError:
        return {}


def save_state(config: Config, state: dict[str, Any]) -> None:
    path = _state_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dumps(state), encoding="utf-8")


def _load_cache(config: Config) -> dict[str, Any]:
    path = _cache_path(config)
    if not path.exists():
        return {}
    try:
        return loads(path.read_text(encoding="utf-8"), {}) or {}
    except ValueError:
        return {}


def _save_cache(config: Config, cache: dict[str, Any]) -> None:
    path = _cache_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dumps(cache), encoding="utf-8")


# --- platform reads ---------------------------------------------------------


def _retry(fn: Callable[[], Any], *, attempts: int, label: str) -> Any:
    """Retry a platform call, waiting out rate limits instead of failing."""
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except PlatformError as exc:
            last = exc
            wait = 20.0 * attempt
            if exc.status == 429:
                wait = max(wait, 60.0 * attempt)
            logger.warning("%s failed (attempt %s/%s): %s", label, attempt, attempts, exc)
            if attempt < attempts:
                time.sleep(wait)
    raise last or PlatformError(f"{label} failed")


def fetch_os_alphas(client: PlatformClient, *, attempts: int = 4) -> list[dict[str, Any]]:
    """Return every submitted (out-of-sample) alpha of the account."""
    rows: list[dict[str, Any]] = []
    offset = 0
    limit = 100
    while True:
        payload = _retry(
            lambda: client.get_json(
                "/users/self/alphas",
                params={
                    "status": "ACTIVE",
                    "limit": limit,
                    "offset": offset,
                    "order": "-dateSubmitted",
                },
                poll_seconds=4.0,
                max_wait=180.0,
            ),
            attempts=attempts,
            label="list alphas",
        ) or {}
        batch = payload.get("results") or []
        rows.extend(batch)
        if not payload.get("next") or not batch:
            break
        offset += limit
        time.sleep(0.4)
    return [a for a in rows if a.get("stage") == "OS" and a.get("status") == "ACTIVE"]


def scope_key(alpha: dict[str, Any]) -> str:
    settings = alpha.get("settings") or {}
    return f"{settings.get('region')}_D{settings.get('delay')}"


def is_eligible(alpha: dict[str, Any]) -> bool:
    """Only Power Pool alphas and SuperAlphas accept Osmosis points."""
    if str(alpha.get("type") or "").upper() == "SUPER":
        return True
    for item in alpha.get("classifications") or []:
        if isinstance(item, dict) and "POWER_POOL" in str(item.get("id") or ""):
            return True
    return False


def family_key(alpha: dict[str, Any]) -> str:
    """Coarse data-family label used to avoid stacking near-duplicates."""
    if str(alpha.get("type") or "").upper() == "SUPER":
        return "superalpha"
    code = str((alpha.get("regular") or {}).get("code") or "")
    if not code:
        return "unknown"
    tokens = _IDENTIFIER.findall(code)
    for token in tokens:
        if _FIELD_PREFIX.match(token):
            return token
    for token in tokens:
        if _FUNDAMENTAL.match(token):
            return token.split("_")[0]
    for token in tokens:
        if token not in _GATE_FIELDS and len(token) > 3:
            return token
    return "unknown"


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def os_stats(
    client: PlatformClient,
    alpha_id: str,
    cache: dict[str, Any],
    *,
    ttl_days: int,
) -> dict[str, Any] | None:
    """Cached out-of-sample yearly summary for one alpha."""
    entry = cache.get(alpha_id)
    now = utc_now()
    if isinstance(entry, dict):
        fetched = parse_iso(entry.get("fetched_at"))
        entry_ttl = 1 if entry.get("failed") else ttl_days
        if fetched is not None and (now - fetched).days < entry_ttl:
            return entry.get("os")
    try:
        payload = _retry(
            lambda: client.get_json(
                f"/alphas/{alpha_id}/recordsets/yearly-stats", poll_seconds=3.0, max_wait=120.0
            ),
            attempts=2,
            label=f"yearly-stats {alpha_id}",
        )
    except (PlatformError, ValueError) as exc:
        logger.debug("No yearly stats for %s: %s", alpha_id, exc)
        cache[alpha_id] = {
            "fetched_at": now.isoformat(timespec="seconds"),
            "os": None,
            "failed": True,
        }
        return None
    records = (payload or {}).get("records") or []
    os_rows = [row for row in records if len(row) > 11 and row[11] == "OS"]
    summary = None
    if os_rows:
        row = os_rows[-1]
        summary = {
            "sharpe": _num(row[6]),
            "fitness": _num(row[10]),
            "turnover": _num(row[5]),
            "returns": _num(row[7]),
            "pnl": _num(row[1]),
            "year": str(row[0]),
        }
    cache[alpha_id] = {"fetched_at": now.isoformat(timespec="seconds"), "os": summary}
    return summary


# --- scoring ----------------------------------------------------------------


def score_alpha(
    alpha: dict[str, Any],
    os_summary: dict[str, Any] | None,
    *,
    turnover_penalty: float = 1.6,
    max_turnover: float = 0.40,
) -> float:
    """Forward-looking quality score: OS Sharpe first, IS only as a fallback."""
    metrics = alpha.get("is") or {}
    is_sharpe = _num(metrics.get("sharpe")) or 0.0
    os_sharpe = _num((os_summary or {}).get("sharpe"))
    if os_sharpe is not None:
        base = os_sharpe
    elif str(alpha.get("type") or "").upper() == "SUPER":
        base = min(1.5, 0.45 * is_sharpe)
    else:
        base = min(1.15, 0.33 * is_sharpe)
    turnover = _num(metrics.get("turnover")) or 0.0
    if turnover > 0.15:
        base -= (turnover - 0.15) * turnover_penalty
    if turnover > max_turnover:
        base -= 1.0
    prod_corr = _num(metrics.get("prodCorrelation")) or 0.0
    if prod_corr >= 0.95:
        base -= 0.15
    return round(base, 4)


# --- weight maths (pure, unit-tested) --------------------------------------


def allocate_points(
    weights: Iterable[float],
    *,
    total: int = SCOPE_POINTS,
    cap: float = 0.12,
    floor: float = 0.035,
) -> list[int]:
    """Turn relative weights into integer point amounts summing to ``total``."""
    raw = [max(1e-6, float(w)) for w in weights]
    if not raw:
        return []
    # Keep the caps feasible: n*floor must stay below 1 and n*cap above it.
    count = len(raw)
    floor = min(floor, 0.9 / count)
    cap = max(cap, 1.05 / count)
    values = [w / sum(raw) for w in raw]
    for _ in range(400):
        over = [i for i, v in enumerate(values) if v > cap + 1e-12]
        under = [i for i, v in enumerate(values) if v < floor - 1e-12]
        if not over and not under:
            break
        if over:
            index = over[0]
            excess = values[index] - cap
            values[index] = cap
            others = [i for i in range(count) if i != index]
            pool = sum(values[i] for i in others)
            if pool <= 0:
                break
            for i in others:
                values[i] += excess * values[i] / pool
        else:
            index = under[0]
            need = floor - values[index]
            values[index] = floor
            others = [i for i in range(count) if i != index and values[i] > floor]
            pool = sum(values[i] for i in others)
            if pool <= 0:
                break
            for i in others:
                values[i] -= need * values[i] / pool
    points = [round(v * total) for v in values]
    diff = total - sum(points)
    order = sorted(range(count), key=lambda i: -values[i])
    cursor = 0
    while diff != 0 and order:
        index = order[cursor % len(order)]
        step = 1 if diff > 0 else -1
        if points[index] + step > 0:
            points[index] += step
            diff -= step
        cursor += 1
    return points


def validate_plan(
    plan: dict[str, dict[str, int]],
    *,
    min_scopes: int = MIN_SCOPES,
) -> list[str]:
    """Return human-readable problems with a scope -> {alpha_id: points} plan."""
    problems: list[str] = []
    if len(plan) < min_scopes:
        problems.append(f"only {len(plan)} scope(s) configured, need at least {min_scopes}")
    for scope, members in sorted(plan.items()):
        total = sum(members.values())
        if total != SCOPE_POINTS:
            problems.append(f"{scope}: {total} points (must be exactly {SCOPE_POINTS})")
        if len(members) < MIN_ALPHAS:
            problems.append(f"{scope}: {len(members)} alphas (must be at least {MIN_ALPHAS})")
    return problems


# --- candidate selection ----------------------------------------------------


def _score_map(
    config: Config,
    client: PlatformClient,
    alphas: list[dict[str, Any]],
    *,
    fetch_budget: list[int],
) -> dict[str, float]:
    ttl = int(_cfg(config, "os_cache_ttl_days", 30))
    cache = _load_cache(config)
    scores: dict[str, float] = {}
    for alpha in alphas:
        alpha_id = str(alpha.get("id"))
        summary = None
        entry = cache.get(alpha_id)
        fresh = False
        if isinstance(entry, dict):
            fetched = parse_iso(entry.get("fetched_at"))
            entry_ttl = 1 if entry.get("failed") else ttl
            fresh = fetched is not None and (utc_now() - fetched).days < entry_ttl
            if fresh:
                summary = entry.get("os")
        if not fresh and fetch_budget[0] > 0:
            fetch_budget[0] -= 1
            summary = os_stats(client, alpha_id, cache, ttl_days=ttl)
        scores[alpha_id] = score_alpha(
            alpha,
            summary,
            turnover_penalty=float(_cfg(config, "turnover_penalty", 1.6)),
            max_turnover=float(_cfg(config, "max_turnover", 0.40)),
        )
    _save_cache(config, cache)
    return scores


def threshold_for(config: Config) -> float:
    return float(_cfg(config, "min_alpha_score", 0.0))


def _select(
    pool: list[dict[str, Any]],
    scores: dict[str, float],
    *,
    target: int,
    family_cap: int,
    super_cap: int,
    threshold: float,
) -> list[dict[str, Any]]:
    ranked = sorted(pool, key=lambda a: -scores.get(str(a.get("id")), 0.0))
    picked: list[dict[str, Any]] = []
    families: dict[str, int] = {}
    supers = 0
    for alpha in ranked:
        if scores.get(str(alpha.get("id")), 0.0) < threshold:
            continue
        if str(alpha.get("type") or "").upper() == "SUPER":
            if supers >= super_cap:
                continue
        family = family_key(alpha)
        if families.get(family, 0) >= family_cap:
            continue
        picked.append(alpha)
        families[family] = families.get(family, 0) + 1
        if str(alpha.get("type") or "").upper() == "SUPER":
            supers += 1
        if len(picked) >= target:
            break
    return picked


def _weights_for(
    members: list[dict[str, Any]],
    scores: dict[str, float],
    previous: dict[str, int] | None,
    *,
    blend: float,
    parked: int = 0,
    cap: float = 0.12,
    floor: float = 0.035,
) -> list[int]:
    """Score weights, optionally anchored on the current allocation.

    ``parked`` alphas keep the platform minimum of 1 point, so the weighted
    members have to share ``SCOPE_POINTS - parked``.
    """
    previous = previous or {}
    shares = []
    for alpha in members:
        shares.append(max(0.2, scores.get(str(alpha.get("id")), 0.0) + 0.8) ** 0.8)
    total_share = sum(shares) or 1.0
    blended = []
    for alpha, share in zip(members, shares):
        alpha_id = str(alpha.get("id"))
        base = share / total_share
        current = previous.get(alpha_id, 0)
        if current:
            blended.append(blend * (current / SCOPE_POINTS) + (1 - blend) * base)
        else:
            blended.append(base)
    return allocate_points(blended, total=SCOPE_POINTS - parked, cap=cap, floor=floor)


# --- planning ---------------------------------------------------------------


def plan_scopes(
    config: Config,
    alphas: list[dict[str, Any]],
    scores: dict[str, float],
    current_scopes: dict[str, dict[str, int]],
    *,
    ineligible: set[str] | None = None,
) -> tuple[dict[str, dict[str, int]], list[str]]:
    """Work out the target allocation for every scope worth configuring."""
    min_scopes = int(_cfg(config, "min_scopes", MIN_SCOPES))
    max_scopes = int(_cfg(config, "max_scopes", 4))
    target = int(_cfg(config, "target_alphas_per_scope", 15))
    family_cap = int(_cfg(config, "family_cap", 2))
    super_cap = int(_cfg(config, "super_alpha_cap", 3))
    drop_score = float(_cfg(config, "drop_score", -0.75))
    blend = float(_cfg(config, "weight_blend", 0.5))
    cap = float(_cfg(config, "max_weight", 0.12))
    floor = float(_cfg(config, "min_weight", 0.035))
    skip = ineligible or set()

    groups: dict[str, list[dict[str, Any]]] = {}
    for alpha in alphas:
        if str(alpha.get("id")) in skip or not is_eligible(alpha):
            continue
        groups.setdefault(scope_key(alpha), []).append(alpha)

    notes: list[str] = []
    plan: dict[str, dict[str, int]] = {}

    # Only scopes that can reach the minimum are worth configuring, and a
    # scope that is already configured keeps its slot (rank stability).
    viable = {scope: pool for scope, pool in groups.items() if len(pool) >= MIN_ALPHAS}
    ranked_scopes = sorted(
        viable.items(),
        key=lambda item: (
            0 if current_scopes.get(item[0]) else 1,
            -max(scores.get(str(a.get("id")), 0.0) for a in item[1]),
        ),
    )[:max_scopes]

    for scope, pool in ranked_scopes:
        by_id = {str(a.get("id")): a for a in pool}
        current = dict(current_scopes.get(scope) or {})
        alive = [aid for aid in current if aid in by_id]
        lost = [aid for aid in current if aid not in by_id]
        valid_before = (
            sum(current.values()) == SCOPE_POINTS
            and len(alive) >= MIN_ALPHAS
            and not lost
        )

        if valid_before and not _wants_swaps(config, alive, pool, scores, current):
            plan[scope] = dict(current)
            continue

        members = [by_id[aid] for aid in alive]
        if valid_before:
            members = _swap(config, scope, members, pool, scores, notes)
        else:
            if lost:
                notes.append(f"{scope}: {len(lost)} alpha(s) no longer allocatable")
            kept = [a for a in members if scores.get(str(a.get("id")), 0.0) >= drop_score]
            for alpha in members:
                if alpha not in kept:
                    notes.append(
                        f"{scope}: bench {alpha.get('id')} (score "
                        f"{scores.get(str(alpha.get('id')), 0.0):.2f})"
                    )
            members = kept
            selected = {str(a.get("id")) for a in members}
            if len(members) < target:
                extra = _select(
                    [a for a in pool if str(a.get("id")) not in selected],
                    scores,
                    target=target - len(members),
                    family_cap=family_cap,
                    super_cap=super_cap,
                    threshold=threshold_for(config),
                )
                members.extend(extra)

        selected_ids = {str(a.get("id")) for a in members}
        if len(members) < MIN_ALPHAS:
            # Fill with whatever is left, best score first, ignoring the caps.
            leftovers = sorted(
                (a for a in pool if str(a.get("id")) not in selected_ids),
                key=lambda a: -scores.get(str(a.get("id")), 0.0),
            )
            while len(members) < MIN_ALPHAS and leftovers:
                members.append(leftovers.pop(0))
                selected_ids.add(str(members[-1].get("id")))
            if len(members) < MIN_ALPHAS:
                notes.append(
                    f"{scope}: only {len(members)} eligible alphas, scope not configurable"
                )
                continue

        # Alphas that already hold points but are no longer worth weight stay
        # in the scope at the platform minimum of 1 point ("parked"), which
        # also keeps the >=10 alphas rule safe.
        parked = [aid for aid in alive if aid not in selected_ids]
        points = _weights_for(
            members,
            scores,
            current,
            blend=blend,
            parked=len(parked),
            cap=cap,
            floor=floor,
        )
        mapping = {str(a.get("id")): p for a, p in zip(members, points) if p > 0}
        for aid in parked:
            mapping[aid] = 1
        plan[scope] = mapping

    if len(plan) < min_scopes:
        notes.append(
            f"only {len(plan)} valid scope(s) available; the platform needs {min_scopes}"
        )
    return plan, notes


def _wants_swaps(
    config: Config,
    alive: list[str],
    pool: list[dict[str, Any]],
    scores: dict[str, float],
    current: dict[str, int],
) -> bool:
    """True when a valid scope has a clearly bad member worth replacing."""
    if not alive:
        return False
    drop_score = float(_cfg(config, "drop_score", -0.75))
    min_gain = float(_cfg(config, "swap_min_gain", 0.5))
    worst = min(alive, key=lambda aid: scores.get(aid, 0.0))
    if scores.get(worst, 0.0) >= drop_score:
        return False
    best = _select(
        [a for a in pool if str(a.get("id")) not in current],
        scores,
        target=1,
        family_cap=int(_cfg(config, "family_cap", 2)),
        super_cap=int(_cfg(config, "super_alpha_cap", 3)),
        threshold=threshold_for(config),
    )
    if not best:
        return False
    return scores.get(str(best[0].get("id")), 0.0) - scores.get(worst, 0.0) >= min_gain


def _swap(
    config: Config,
    scope: str,
    members: list[dict[str, Any]],
    pool: list[dict[str, Any]],
    scores: dict[str, float],
    notes: list[str],
) -> list[dict[str, Any]]:
    """Replace at most ``max_swaps_per_scope`` clearly bad members."""
    drop_score = float(_cfg(config, "drop_score", -0.75))
    min_gain = float(_cfg(config, "swap_min_gain", 0.5))
    max_swaps = max(1, int(_cfg(config, "max_swaps_per_scope", 2)))
    family_cap = int(_cfg(config, "family_cap", 2))
    super_cap = int(_cfg(config, "super_alpha_cap", 3))
    selected_ids = {str(a.get("id")) for a in members}
    swapped = 0
    for aid in sorted(selected_ids, key=lambda x: scores.get(x, 0.0)):
        if swapped >= max_swaps:
            break
        if scores.get(aid, 0.0) >= drop_score:
            break
        incoming = _select(
            [a for a in pool if str(a.get("id")) not in selected_ids],
            scores,
            target=1,
            family_cap=family_cap,
            super_cap=super_cap,
            threshold=threshold_for(config),
        )
        if not incoming:
            break
        best = incoming[0]
        best_id = str(best.get("id"))
        if scores.get(best_id, 0.0) - scores.get(aid, 0.0) < min_gain:
            break
        members = [a for a in members if str(a.get("id")) != aid] + [best]
        selected_ids.discard(aid)
        selected_ids.add(best_id)
        swapped += 1
        notes.append(
            f"{scope}: swap {aid} ({scores.get(aid, 0.0):.2f}) -> "
            f"{best_id} ({scores.get(best_id, 0.0):.2f})"
        )
    return members


# --- applying ---------------------------------------------------------------


def diff_plan(
    plan: dict[str, dict[str, int]],
    current_scopes: dict[str, dict[str, int]],
) -> list[tuple[str, str, int, int]]:
    """(scope, alpha_id, old, new) for every alpha whose points must change."""
    steps: list[tuple[str, str, int, int]] = []
    for scope, members in plan.items():
        current = dict(current_scopes.get(scope) or {})
        for alpha_id, points in members.items():
            old = int(current.get(alpha_id, 0) or 0)
            if old != points:
                steps.append((scope, alpha_id, old, points))
    return steps


def apply_plan(
    config: Config,
    client: PlatformClient,
    plan: dict[str, dict[str, int]],
    current_scopes: dict[str, dict[str, int]],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """PATCH the differences, decreases first so a scope never overshoots."""
    steps = diff_plan(plan, current_scopes)
    steps.sort(key=lambda item: (item[3] - item[2]) >= 0)
    applied: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    errors: list[str] = []
    gap = float(_cfg(config, "patch_gap_seconds", 1.0))
    for scope, alpha_id, old, new in steps:
        if dry_run:
            applied.append({"scope": scope, "alpha_id": alpha_id, "from": old, "to": new})
            continue
        try:
            client.request("PATCH", f"/alphas/{alpha_id}", json_body={"osmosisPoints": new})
            applied.append({"scope": scope, "alpha_id": alpha_id, "from": old, "to": new})
            logger.info("Osmosis %s: %s %s -> %s", scope, alpha_id, old, new)
        except PlatformError as exc:
            if exc.status == 400:
                rejected.append({"alpha_id": alpha_id, "scope": scope, "error": str(exc)[:200]})
                logger.warning("Platform rejected osmosis points for %s", alpha_id)
            else:
                errors.append(f"{alpha_id}: {exc}")
        time.sleep(gap)
    return {"applied": applied, "rejected": rejected, "errors": errors, "dry_run": dry_run}


# --- reporting --------------------------------------------------------------


def render_report(
    config: Config,
    plan: dict[str, dict[str, int]],
    alphas: list[dict[str, Any]],
    scores: dict[str, float],
    *,
    result: dict[str, Any] | None,
    notes: list[str],
    problems: list[str],
) -> str:
    by_id = {str(a.get("id")): a for a in alphas}
    lines: list[str] = [f"# Osmosis 分配维护 {date_local()}", ""]
    lines.append(f"- 生成时间：{local_now().strftime('%Y-%m-%d %H:%M:%S')} (CST)")
    lines.append(
        f"- 规则：每 scope 恰好 {SCOPE_POINTS:,} 点 / ≥{MIN_ALPHAS} 个 Alpha / ≥{MIN_SCOPES} 个 scope"
    )
    if result is not None:
        applied = result.get("applied") or []
        rejected = result.get("rejected") or []
        errors = result.get("errors") or []
        mode = "dry-run" if result.get("dry_run") else "applied"
        lines.append(
            f"- 执行：{mode}，变更 {len(applied)} 个，被拒 {len(rejected)} 个，错误 {len(errors)} 个"
        )
    total = sum(sum(m.values()) for m in plan.values())
    lines.append(
        f"- 合计：{len(plan)} 个 scope，{sum(len(m) for m in plan.values())} 个 Alpha，{total:,} 点"
    )
    lines.append("")
    if problems:
        lines.append("## 校验问题")
        lines.append("")
        for problem in problems:
            lines.append(f"- ⚠️ {problem}")
        lines.append("")
    lines.append("## 明细")
    lines.append("")
    for scope in sorted(plan):
        members = plan[scope]
        lines.append(f"### {scope}（{len(members)} 个，{sum(members.values()):,} 点）")
        lines.append("")
        lines.append("| Alpha | 点数 | 评分 | 类型 | Universe | 换手 |")
        lines.append("|---|---|---|---|---|---|")
        for alpha_id, points in sorted(members.items(), key=lambda kv: -kv[1]):
            alpha = by_id.get(alpha_id) or {}
            settings = alpha.get("settings") or {}
            metrics = alpha.get("is") or {}
            kind = "SuperAlpha" if str(alpha.get("type") or "").upper() == "SUPER" else "Regular"
            turnover = metrics.get("turnover")
            turnover_text = (
                f"{turnover * 100:.1f}%" if isinstance(turnover, (int, float)) else "-"
            )
            lines.append(
                f"| {alpha_id} | {points:,} | {scores.get(alpha_id, 0.0):.2f} | {kind} | "
                f"{settings.get('universe') or '-'} | {turnover_text} |"
            )
        lines.append("")
    if notes:
        lines.append("## 变更说明")
        lines.append("")
        for note in notes:
            lines.append(f"- {note}")
        lines.append("")
    if result is not None and result.get("rejected"):
        lines.append("## 平台拒绝")
        lines.append("")
        for item in result["rejected"]:
            lines.append(
                f"- {item['alpha_id']}（{item['scope']}）：不接受点数，已加入黑名单"
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def _write_report(config: Config, text: str) -> str:
    directory = config.reports_dir / "osmosis"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{date_local()}.md"
    path.write_text(text, encoding="utf-8")
    return str(path)


# --- orchestration ----------------------------------------------------------


def current_allocation(alphas: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Read the allocation that is live on the platform right now."""
    scopes: dict[str, dict[str, int]] = {}
    for alpha in alphas:
        points = alpha.get("osmosisPoints")
        if not points:
            continue
        scopes.setdefault(scope_key(alpha), {})[str(alpha.get("id"))] = int(points)
    return scopes


def merged_current(
    alphas: list[dict[str, Any]], state: dict[str, Any]
) -> dict[str, dict[str, int]]:
    """Live allocation, filled out with what the last run recorded.

    The platform wins, but an alpha we allocated earlier may be missing from a
    filtered listing while still holding points, so the recorded map is used
    as the fallback for those.
    """
    live = current_allocation(alphas)
    recorded = state.get("scopes") or {}
    merged: dict[str, dict[str, int]] = {}
    for scope in set(live) | set(recorded):
        ids: dict[str, int] = {}
        for alpha_id, points in ((recorded.get(scope) or {}).get("ids") or {}).items():
            ids[str(alpha_id)] = int(points)
        for alpha_id, points in (live.get(scope) or {}).items():
            ids[str(alpha_id)] = int(points)
        if ids:
            merged[scope] = ids
    return merged


def status(config: Config, *, client: PlatformClient | None = None) -> dict[str, Any]:
    """Live compliance snapshot (no writes)."""
    client = client or PlatformClient.from_config(config)
    alphas = fetch_os_alphas(client)
    live = current_allocation(alphas)
    problems = validate_plan(live, min_scopes=int(_cfg(config, "min_scopes", MIN_SCOPES)))
    consultant: dict[str, Any] = {}
    try:
        consultant = client.get("/users/self/consultant").json() or {}
    except PlatformError:
        consultant = {}
    leaderboard = consultant.get("leaderboard") or {}
    return {
        "scopes": {
            scope: {
                "alphas": len(members),
                "points": sum(members.values()),
                "valid": sum(members.values()) == SCOPE_POINTS and len(members) >= MIN_ALPHAS,
            }
            for scope, members in sorted(live.items())
        },
        "problems": problems,
        "valid": not problems,
        "daily_osmosis_rank": leaderboard.get("dailyOsmosisRank"),
        "submissions": leaderboard.get("submissionsCount"),
        "total_alphas": len(alphas),
        "eligible_alphas": sum(1 for a in alphas if is_eligible(a)),
    }


def build_plan(
    config: Config,
    *,
    client: PlatformClient | None = None,
    fetch_budget: int | None = None,
) -> tuple[
    dict[str, dict[str, int]],
    list[str],
    list[str],
    list[dict[str, Any]],
    dict[str, float],
]:
    """Fetch the platform state and compute the target allocation."""
    client = client or PlatformClient.from_config(config)
    client.ensure_authenticated()
    alphas = fetch_os_alphas(client)
    budget = [
        int(_cfg(config, "max_os_fetches_per_run", 60))
        if fetch_budget is None
        else int(fetch_budget)
    ]
    scores = _score_map(config, client, alphas, fetch_budget=budget)
    state = load_state(config)
    current = merged_current(alphas, state)
    plan, notes = plan_scopes(
        config,
        alphas,
        scores,
        current,
        ineligible=set(state.get("ineligible") or []),
    )
    problems = validate_plan(plan, min_scopes=int(_cfg(config, "min_scopes", MIN_SCOPES)))
    return plan, notes, problems, alphas, scores


def maintain(
    config: Config,
    *,
    dry_run: bool = False,
    force: bool = False,
    report: bool = True,
) -> dict[str, Any]:
    """Ensure every configured scope stays valid, then record what changed."""
    state = load_state(config)
    if not force and not bool(_cfg(config, "enabled", True)):
        return {"skipped": "disabled"}
    client = PlatformClient.from_config(config)
    plan, notes, problems, alphas, scores = build_plan(config, client=client)
    current = merged_current(alphas, state)

    result: dict[str, Any] | None = None
    if problems:
        logger.warning("Osmosis plan is not valid: %s", problems)
        alert(config, "WARNING", "osmosis_plan_invalid", problems)
        # An invalid plan must never be pushed to the platform.
        result = {"applied": [], "rejected": [], "errors": problems, "dry_run": True}
    else:
        result = apply_plan(config, client, plan, current, dry_run=dry_run)
        if result["rejected"]:
            # Retry once without the alphas the platform refused.
            rejected_ids = [item["alpha_id"] for item in result["rejected"]]
            state["ineligible"] = sorted(
                set(state.get("ineligible") or []) | set(rejected_ids)
            )
            save_state(config, state)
            plan, extra_notes, problems, alphas, scores = build_plan(
                config, client=client, fetch_budget=0
            )
            notes.extend(extra_notes)
            current = merged_current(alphas, state)
            if not problems:
                retry = apply_plan(config, client, plan, current, dry_run=dry_run)
                result["applied"].extend(retry["applied"])
                result["rejected"] = retry["rejected"]
                result["errors"] = retry["errors"]
            else:
                alert(config, "ERROR", "osmosis_replan_invalid", problems)

    if not dry_run and not problems:
        state["scopes"] = {
            scope: {"ids": dict(members), "points": sum(members.values())}
            for scope, members in plan.items()
        }
        state["updated_at"] = utc_now_iso()
    state["last_run_at"] = utc_now_iso()
    state["last_run_date"] = date_local()
    state["last_status"] = "dry_run" if dry_run else ("ok" if not problems else "invalid")
    state["last_notes"] = notes
    save_state(config, state)

    path = None
    if report and bool(_cfg(config, "report", True)):
        text = render_report(
            config, plan, alphas, scores, result=result, notes=notes, problems=problems
        )
        path = _write_report(config, text)

    summary = {
        "dry_run": dry_run,
        "scopes": {
            scope: {"alphas": len(members), "points": sum(members.values())}
            for scope, members in plan.items()
        },
        "changes": len((result or {}).get("applied") or []),
        "rejected": len((result or {}).get("rejected") or []),
        "problems": problems,
        "notes": notes,
        "report": path,
    }
    if not problems and not dry_run and summary["changes"]:
        alert(config, "INFO", "osmosis_applied", summary)
    return summary
