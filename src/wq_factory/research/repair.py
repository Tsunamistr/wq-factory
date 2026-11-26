"""Near-miss repair: mutate high-quality factors that failed one check."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from ..config import Config
from ..db.candidates import add_candidates
from ..db.connection import connection, row_to_dict
from ..logging import get_logger
from ..platform.settings import merge_settings
from ..policies.direction import get_active_direction
from ..utils.json import loads

logger = get_logger("research.repair")

NEUTRALIZATIONS = (
    "STATISTICAL",
    "INDUSTRY",
    "SUBINDUSTRY",
    "SECTOR",
    "CROWDING",
    "SLOW_AND_FAST",
)

# Smaller universes to try when the alpha fails on a sub-universe.
SUB_UNIVERSE_CHAIN: dict[str, tuple[str, ...]] = {
    "TOP3000": ("TOP1000", "TOP500"),
    "TOP2000": ("TOP1000", "TOP500"),
    "TOP1000": ("TOP500",),
}

_GROUP_IN_EXPRESSION = re.compile(r",\s*(sector|industry|subindustry|market|country)\s*\)")
_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")
_CALL = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_GROUP_FIELDS = {"sector", "industry", "subindustry", "market", "country"}


def _family(expression: str) -> str:
    """Cheap structural family: operators kept, fields and numbers abstracted."""
    calls = set(_CALL.findall(expression))
    text = _NUMBER.sub("N", expression or "")
    tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text))
    for token in sorted(tokens, key=len, reverse=True):
        if token in calls or token in _GROUP_FIELDS:
            continue
        text = re.sub(rf"\b{re.escape(token)}\b", "F", text)
    return re.sub(r"\s+", " ", text).strip()


def find_near_misses(config: Config, limit: int = 5) -> list[dict[str, Any]]:
    min_sharpe = float(config.get("research.repair_min_sharpe", 1.0))
    min_fitness = float(config.get("research.repair_min_fitness", 0.4))
    max_variants = int(config.get("research.repair_variants_per_alpha", 3))
    max_children = int(config.get("research.repair_max_children", 0)) or max_variants * 2
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.expression, a.settings_json, a.platform_alpha_id,
                   e.sharpe, e.fitness, e.turnover, e.reason
            FROM evaluations e
            JOIN alphas a ON a.id = e.alpha_id
            WHERE e.tier = 'C'
              AND e.sharpe >= ?
              AND e.fitness >= ?
              AND e.id = (
                  SELECT e2.id FROM evaluations e2
                  WHERE e2.alpha_id = a.id ORDER BY e2.rowid DESC LIMIT 1
              )
              AND (
                  SELECT COUNT(*) FROM expression_candidates c
                  WHERE c.source = 'repair:' || a.id
              ) < ?
            ORDER BY e.fitness DESC, e.sharpe DESC
            LIMIT ?
            """,
            (min_sharpe, min_fitness, max_children, max(limit * 4, limit)),
        ).fetchall()
        max_sub_universe = int(
            config.get("research.repair_sub_universe_max_failures", 3)
        )
        sub_universe_failures: Counter[str] = Counter()
        if max_sub_universe > 0:
            failure_rows = conn.execute(
                """
                SELECT parent.expression AS parent_expression
                FROM expression_candidates c
                JOIN alphas parent ON parent.id = substr(c.source, 8)
                JOIN evaluations e ON e.alpha_id = c.alpha_id
                WHERE c.source LIKE 'repair:%'
                  AND e.reason LIKE '%LOW_SUB_UNIVERSE_SHARPE%'
                  AND e.id = (
                      SELECT e2.id FROM evaluations e2
                      WHERE e2.alpha_id = c.alpha_id
                      ORDER BY e2.rowid DESC LIMIT 1
                  )
                """
            ).fetchall()
            for failure in failure_rows:
                sub_universe_failures[
                    _family(str(failure["parent_expression"] or ""))
                ] += 1
        max_depth = int(config.get("research.repair_max_depth", 2))
        depth_cache: dict[str, int] = {}

        def repair_depth(alpha_id: str) -> int:
            if alpha_id in depth_cache:
                return depth_cache[alpha_id]
            depth = 0
            current = alpha_id
            visited: set[str] = set()
            while depth <= max_depth and current not in visited:
                visited.add(current)
                row = conn.execute(
                    "SELECT source FROM expression_candidates WHERE alpha_id = ? LIMIT 1",
                    (current,),
                ).fetchone()
                if not row:
                    break
                source = str(row["source"] or "")
                if not source.startswith("repair:"):
                    break
                current = source.split(":", 1)[1]
                depth += 1
            depth_cache[alpha_id] = depth
            return depth

        direction = get_active_direction(config)
        if direction:
            filtered = []
            target_region = str(direction.get("region") or "").upper()
            target_universe = str(direction.get("universe") or "")
            target_delay = direction.get("delay")
            for row in rows:
                settings = loads(row["settings_json"], {}) or {}
                if target_region and str(settings.get("region") or "").upper() != target_region:
                    continue
                if target_universe and str(settings.get("universe") or "") != target_universe:
                    continue
                if target_delay is not None:
                    try:
                        if int(settings.get("delay")) != int(target_delay):
                            continue
                    except (TypeError, ValueError):
                        continue
                filtered.append(row)
            rows = filtered
        row_depths = [repair_depth(str(row["id"])) for row in rows]

    max_per_family = int(config.get("research.repair_max_per_family", 2))
    depth_by_id = {str(row["id"]): depth for row, depth in zip(rows, row_depths)}
    counts: dict[str, int] = {}
    selected: list[dict[str, Any]] = []

    def projected_fitness(item: dict[str, Any]) -> float:
        """Fitness after reducing turnover to the 12.5% Fitness floor.

        Fitness = Sharpe * sqrt(returns / max(turnover, 0.125)), so a candidate
        above 12.5% turnover can cross the line just by trading less.
        """
        fitness = float(item.get("fitness") or 0.0)
        turnover = float(item.get("turnover") or 0.0)
        if turnover > 0.125:
            return fitness * (turnover / 0.125) ** 0.5
        return fitness

    ordered = sorted(
        (row_to_dict(row) for row in rows),
        key=projected_fitness,
        reverse=True,
    )
    for item in ordered:
        alpha_id = str(item.get("id"))
        if depth_by_id.get(alpha_id, 0) >= max_depth:
            continue
        family = _family(str(item.get("expression") or ""))
        if (
            max_sub_universe > 0
            and "LOW_SUB_UNIVERSE_SHARPE" in str(item.get("reason") or "")
            and sub_universe_failures.get(family, 0) >= max_sub_universe
        ):
            continue
        if counts.get(family, 0) >= max_per_family:
            continue
        counts[family] = counts.get(family, 0) + 1
        selected.append(item)
        if len(selected) >= limit:
            break
    return selected


def _mutations(config: Config, alpha: dict[str, Any], max_variants: int = 3) -> list[dict[str, Any]]:
    expression = str(alpha.get("expression") or "")
    reason = str(alpha.get("reason") or "")
    base = merge_settings(config, loads(alpha.get("settings_json"), {}) or {})
    original_neutralization = str(base.get("neutralization") or "")
    universe = str(base.get("universe") or "")
    groups_in_expression = {match.lower() for match in _GROUP_IN_EXPRESSION.findall(expression)}

    items: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[tuple[str, Any], ...]]] = set()

    def add(expression_value: str, settings: dict[str, Any], note: str) -> None:
        if len(items) >= max_variants:
            return
        signature = (expression_value, tuple(sorted(settings.items())))
        if signature in seen:
            return
        seen.add(signature)
        items.append(
            {
                "expression": expression_value,
                "settings": settings,
                "hypothesis": f"repair {alpha.get('id')}: {note}; original failure: {reason[:120]}",
            }
        )

    def add_settings(note: str, **changes: Any) -> None:
        settings = dict(base)
        settings.update(changes)
        add(expression, settings, note)

    sub_universe_failure = "LOW_SUB_UNIVERSE_SHARPE" in reason
    weight_failure = "CONCENTRATED_WEIGHT" in reason

    # Ordered by expected impact: the first mutations are the strongest levers.
    if sub_universe_failure:
        # The sub-universe test usually fails because the signal leans on
        # small/illiquid names. Try removing that exposure before changing the
        # universe, which often destroys the signal entirely.
        add(
            f"trade_when(rank(ts_mean(volume, 20)) > 0.2, {expression}, -1)",
            dict(base),
            "liquidity filter for sub-universe",
        )
        add(
            f"vector_neut({expression}, rank(cap))",
            dict(base),
            "size orthogonalization for sub-universe",
        )
        if "market" not in groups_in_expression:
            add(
                f"group_neutralize({expression}, market)",
                dict(base),
                "market neutralization for sub-universe",
            )
        for target in SUB_UNIVERSE_CHAIN.get(universe, ()):
            add_settings(f"universe {universe} -> {target}", universe=target)

    if sub_universe_failure or weight_failure:
        for group in ("industry", "sector", "subindustry"):
            if group in groups_in_expression:
                continue
            add(
                f"group_neutralize({expression}, {group})",
                dict(base),
                f"group_neutralize {group}",
            )

    # Fitness is Sharpe * sqrt(returns / max(turnover, 0.125)). When turnover
    # is high, reducing it is the most direct way to cross the Fitness line.
    turnover = float(alpha.get("turnover") or 0.0)
    fitness_failure = "LOW_FITNESS" in reason
    turnover_failure = "HIGH_TURNOVER" in reason
    if (fitness_failure or turnover_failure or turnover > 0.20) and turnover > 0.12:
        for decay in (12, 20, 30):
            if decay == base.get("decay"):
                continue
            add_settings(
                f"decay -> {decay} (reduce turnover for Fitness)",
                decay=decay,
            )
        add(
            f"ts_mean({expression}, 5)",
            dict(base),
            "ts_mean smoothing for Fitness",
        )

    for neutralization in NEUTRALIZATIONS:
        if neutralization == original_neutralization:
            continue
        if neutralization.lower() in groups_in_expression:
            continue
        add_settings(f"neutralization -> {neutralization}", neutralization=neutralization)

    for truncation in (0.05, 0.01):
        if truncation == base.get("truncation"):
            continue
        add_settings(f"truncation -> {truncation}", truncation=truncation)

    for decay in (6, 12):
        if decay == base.get("decay"):
            continue
        add_settings(f"decay -> {decay}", decay=decay)

    if not sub_universe_failure and not weight_failure:
        for group in ("industry", "sector"):
            if group in groups_in_expression:
                continue
            add(
                f"group_neutralize({expression}, {group})",
                dict(base),
                f"group_neutralize {group}",
            )

    return items


def _alpha_dataset_id(config: Config, alpha_id: str) -> str | None:
    """Dataset of the alpha's candidate, so theme guards can evaluate it."""
    with connection(config) as conn:
        row = conn.execute(
            "SELECT dataset_id FROM expression_candidates WHERE alpha_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (alpha_id,),
        ).fetchone()
    if row and row["dataset_id"]:
        return str(row["dataset_id"])
    return None


def find_signflips(config: Config, limit: int = 6) -> list[dict[str, Any]]:
    """Strongly negative alphas whose sign, not their information, is wrong.

    A factor at Sharpe -3 is usually the same signal with the opposite
    polarity. Negating the expression flips Sharpe, fitness, returns and the
    Sharpe-based checks at once, so this is a cheaper path to a strong alpha
    than researching a new family.
    """
    max_sharpe = float(config.get("research.signflip_max_sharpe", -1.0))
    min_abs_fitness = float(config.get("research.signflip_min_abs_fitness", 0.5))
    max_children = int(config.get("research.signflip_max_children", 2))
    blocked = [
        str(name)
        for name in (
            config.get("research.signflip_blocked_checks")
            or ["CONCENTRATED_WEIGHT", "UNITS"]
        )
    ]
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.expression, a.settings_json, a.status,
                   e.sharpe, e.fitness, e.turnover, e.reason
            FROM evaluations e
            JOIN alphas a ON a.id = e.alpha_id
            WHERE e.sharpe <= ?
              AND e.fitness <= ?
              AND e.id = (
                  SELECT e2.id FROM evaluations e2
                  WHERE e2.alpha_id = a.id ORDER BY e2.rowid DESC LIMIT 1
              )
              AND a.status NOT IN ('SUBMITTED')
              AND (
                  SELECT COUNT(*) FROM expression_candidates c
                  WHERE c.source = 'signflip:' || a.id
              ) < ?
            ORDER BY e.sharpe ASC
            LIMIT ?
            """,
            (max_sharpe, -abs(min_abs_fitness), max_children, max(limit * 4, limit)),
        ).fetchall()
    picked: list[dict[str, Any]] = []
    for row in rows:
        item = row_to_dict(row)
        reason = str(item.get("reason") or "")
        # Flipping the sign cannot fix these: weights use absolute values.
        if any(name and name in reason for name in blocked):
            continue
        picked.append(item)
        if len(picked) >= limit:
            break
    return picked


_BOUNDED_RANK = re.compile(
    r"^(group_rank|rank|ts_rank|ts_quantile|quantile|group_quantile)\s*\(",
    re.IGNORECASE,
)


def _flip_expression(expression: str) -> str:
    """Return the opposite signal, not just a minus sign.

    ``rank``/``group_rank``/``ts_rank`` live in [0, 1]. Negating them gives
    [-1, 0], which is not the mirror portfolio (the platform's truncation and
    long/short construction treat the two ranges differently). ``1 - x``
    reverses the rank exactly. For zero-centred signals (zscore, winsorized
    composites, trade_when outputs) a plain unary minus is correct.
    """
    text = expression.strip()
    calls = len(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", text))
    if _BOUNDED_RANK.match(text) and calls < 8:
        return f"1 - ({text})"
    return f"-({text})"


def _signflip_items(
    config: Config, alpha: dict[str, Any], max_variants: int = 2
) -> list[dict[str, Any]]:
    expression = str(alpha.get("expression") or "").strip()
    if not expression:
        return []
    base = merge_settings(config, loads(alpha.get("settings_json"), {}) or {})
    flipped = _flip_expression(expression)
    sharpe = float(alpha.get("sharpe") or 0.0)
    reason = str(alpha.get("reason") or "")[:100]
    items: list[dict[str, Any]] = [
        {
            "expression": flipped,
            "settings": dict(base),
            "hypothesis": (
                f"signflip {alpha.get('id')}: negate a {sharpe:+.2f} Sharpe signal; "
                f"original failures: {reason}"
            ),
        }
    ]
    if max_variants > 1 and float(alpha.get("turnover") or 0.0) > 0.20:
        for decay in (12, 20, 30):
            if decay == base.get("decay"):
                continue
            settings = dict(base)
            settings["decay"] = decay
            items.append(
                {
                    "expression": flipped,
                    "settings": settings,
                    "hypothesis": (
                        f"signflip {alpha.get('id')}: negate and raise decay to "
                        f"{decay} to cut turnover"
                    ),
                }
            )
            break
    return items[:max_variants]


def run_signflip(config: Config, limit: int = 6) -> int:
    if not bool(config.get("research.signflip_enabled", True)):
        return 0
    max_variants = int(config.get("research.signflip_variants_per_alpha", 2))
    added = 0
    for alpha in find_signflips(config, limit=limit):
        items = _signflip_items(config, alpha, max_variants=max_variants)
        if not items:
            continue
        settings = loads(alpha.get("settings_json"), {}) or {}
        dataset_id = _alpha_dataset_id(config, str(alpha["id"]))
        added += add_candidates(
            config,
            items,
            source=f"signflip:{alpha['id']}",
            dataset_id=dataset_id,
            dataset_ids=[dataset_id] if dataset_id else None,
            region=settings.get("region"),
            delay=settings.get("delay"),
            universe=settings.get("universe"),
            priority=15,
        )
        logger.info(
            "Signflip %s: %s variants (sharpe=%s fitness=%s)",
            alpha.get("id"),
            len(items),
            alpha.get("sharpe"),
            alpha.get("fitness"),
        )
    return added




def find_champions(config: Config, limit: int = 8) -> list[dict[str, Any]]:
    """Alphas that already passed the gate and are worth mutating.

    A tier A/B alpha proves that the signal survives every platform check;
    its neutralization, decay and truncation are the cheapest dimensions to
    explore without losing that property.
    """
    max_children = int(config.get("research.champion_max_children", 6))
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.expression, a.settings_json, a.platform_alpha_id,
                   e.tier, e.sharpe, e.fitness, e.turnover
            FROM evaluations e
            JOIN alphas a ON a.id = e.alpha_id
            WHERE e.tier IN ('A', 'B')
              AND e.id = (
                  SELECT e2.id FROM evaluations e2
                  WHERE e2.alpha_id = a.id ORDER BY e2.rowid DESC LIMIT 1
              )
              AND a.status NOT IN ('SUBMITTED')
              AND (
                  SELECT COUNT(*) FROM expression_candidates c
                  WHERE c.source = 'champion:' || a.id
              ) < ?
            ORDER BY e.sharpe DESC, e.fitness DESC
            LIMIT ?
            """,
            (max_children, max(limit * 4, limit)),
        ).fetchall()
    return [row_to_dict(row) for row in rows][:limit]


def _champion_items(
    config: Config, alpha: dict[str, Any], max_variants: int = 6
) -> list[dict[str, Any]]:
    expression = str(alpha.get("expression") or "").strip()
    if not expression:
        return []
    base = merge_settings(config, loads(alpha.get("settings_json"), {}) or {})
    tier = str(alpha.get("tier") or "")
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[tuple[str, Any], ...]]] = set()

    def add(note: str, **changes: Any) -> None:
        if len(items) >= max_variants:
            return
        settings = dict(base)
        settings.update(changes)
        signature = (expression, tuple(sorted(settings.items())))
        if signature in seen:
            return
        seen.add(signature)
        items.append(
            {
                "expression": expression,
                "settings": settings,
                "hypothesis": (
                    f"champion {alpha.get('id')} (tier {tier}): {note}; "
                    f"parent sharpe={alpha.get('sharpe')} fitness={alpha.get('fitness')}"
                ),
            }
        )

    for neutralization in ("MARKET", "INDUSTRY", "SUBINDUSTRY", "SECTOR"):
        if neutralization == str(base.get("neutralization") or "").upper():
            continue
        add(f"neutralization -> {neutralization}", neutralization=neutralization)
    for decay in (4, 12, 20):
        if decay == base.get("decay"):
            continue
        add(f"decay -> {decay}", decay=decay)
    for truncation in (0.01, 0.05):
        if truncation == base.get("truncation"):
            continue
        add(f"truncation -> {truncation}", truncation=truncation)
    return items


def run_champion_mutation(config: Config, limit: int = 8) -> int:
    if not bool(config.get("research.champion_enabled", True)):
        return 0
    max_variants = int(config.get("research.champion_variants_per_alpha", 6))
    added = 0
    for alpha in find_champions(config, limit=limit):
        items = _champion_items(config, alpha, max_variants=max_variants)
        if not items:
            continue
        settings = loads(alpha.get("settings_json"), {}) or {}
        dataset_id = _alpha_dataset_id(config, str(alpha["id"]))
        added += add_candidates(
            config,
            items,
            source=f"champion:{alpha['id']}",
            dataset_id=dataset_id,
            dataset_ids=[dataset_id] if dataset_id else None,
            region=settings.get("region"),
            delay=settings.get("delay"),
            universe=settings.get("universe"),
            priority=int(config.get("research.champion_priority", 25)),
        )
        logger.info(
            "Champion %s: %s variants (tier=%s sharpe=%s)",
            alpha.get("id"),
            len(items),
            alpha.get("tier"),
            alpha.get("sharpe"),
        )
    return added


def run_repair(config: Config, limit: int = 5) -> int:
    added = run_signflip(
        config, limit=int(config.get("research.signflip_limit", 6))
    )
    added += run_champion_mutation(
        config, limit=int(config.get("research.champion_limit", 8))
    )
    try:
        from .transfer import run_region_transfer

        added += run_region_transfer(
            config, limit=int(config.get("research.transfer_limit", 4))
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Region transfer failed: %s", exc)
    if not bool(config.get("research.repair_enabled", True)):
        return added
    near_misses = find_near_misses(config, limit=limit)
    if not near_misses:
        return added
    max_variants = int(config.get("research.repair_variants_per_alpha", 3))
    for alpha in near_misses:
        items = _mutations(config, alpha, max_variants=max_variants)
        if not items:
            continue
        settings = loads(alpha.get("settings_json"), {}) or {}
        dataset_id = _alpha_dataset_id(config, str(alpha["id"]))
        added += add_candidates(
            config,
            items,
            source=f"repair:{alpha['id']}",
            dataset_id=dataset_id,
            dataset_ids=[dataset_id] if dataset_id else None,
            region=settings.get("region"),
            delay=settings.get("delay"),
            universe=settings.get("universe"),
            priority=20,
        )
        logger.info(
            "Repair %s: %s variants (sharpe=%s fitness=%s)",
            alpha.get("id"),
            len(items),
            alpha.get("sharpe"),
            alpha.get("fitness"),
        )
    return added
