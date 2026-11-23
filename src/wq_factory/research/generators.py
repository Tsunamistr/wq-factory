"""Deterministic, research-conditioned FASTEXPR generators.

The LLM agents are good at proposing a handful of mechanisms, but expanding a
mechanism into many structurally different expressions is repetitive.  This
module ports the useful parts of the uploaded Alpha Machine pipeline into a
pure, testable library:

* first-order operators (basic + time-series + parameterised time-series)
* group transforms with common and region-specific group pools
* ``trade_when`` regime switches
* cross-field pair / correlation expressions
* the multi-line analyst ``group_compare`` template from ``templates.json``

The module never touches the database, the network or the filesystem.  Callers
(``generator_service``, the CLI and the agent tool) provide fields, history and
feedback; this module only produces validated candidate dictionaries.
"""

from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from ..expressions.arity import validate_arity
from ..expressions.hash import normalize_expression
from ..expressions.lint import lint_expression
from ..expressions.validate import identifiers
from ..policies.pools import expression_fields
from ..research.history import expression_family
from ..utils.json import canonical_json

# ---------------------------------------------------------------------------
# Catalogs distilled from materials/2026-11-08/consultant/machine_lib.py

BASIC_OPS: tuple[str, ...] = (
    "reverse",
    "inverse",
    "rank",
    "zscore",
    "quantile",
    "normalize",
)

TS_OPS: tuple[str, ...] = (
    "ts_rank",
    "ts_zscore",
    "ts_delta",
    "ts_sum",
    "ts_delay",
    "ts_std_dev",
    "ts_mean",
    "ts_arg_min",
    "ts_arg_max",
    "ts_scale",
    "ts_quantile",
)

# Operators that need one extra named parameter.  The Alpha Machine pipeline
# uses the same (operator, window, named_parameter) cartesian product.
PARAM_OPS: tuple[tuple[str, str, tuple[float | int, ...]], ...] = (
    ("ts_percentage", "percentage", (0.5,)),
    ("ts_decay_exp_window", "factor", (0.5,)),
    ("ts_moment", "k", (2, 3, 4)),
    ("ts_entropy", "buckets", (10,)),
)

WINDOWS: tuple[int, ...] = (5, 22, 66, 120, 240)
COMP_WINDOWS: tuple[int, ...] = (5, 22, 66, 240)
MAX_BATCH = 1000

GROUP_OPS: tuple[str, ...] = (
    "group_rank",
    "group_zscore",
    "group_neutralize",
    "group_normalize",
    "group_scale",
)

GROUP_STATS: tuple[str, ...] = ("group_mean", "group_max", "group_min")
COMPARE_OPS: tuple[str, ...] = ("subtract", "vector_neut")
OUTER_TS_OPS: tuple[str, ...] = ("ts_zscore", "ts_rank", "ts_mean")

# Common groups that exist in every supported region.  Bucket expressions make
# the grouping self-contained and do not rely on region-specific data fields.
# ``cap`` exists in every region we trade; ``assets`` / ``debt`` only exist in
# USA, so grouping on them made whole GLB multi-simulations fail with
# "Attempted to use unknown variable 'assets'".
COMMON_GROUPS: tuple[str, ...] = (
    "market",
    "sector",
    "industry",
    "subindustry",
    "bucket(rank(cap), range='0.1, 1, 0.1')",
    "bucket(group_rank(cap, sector), range='0.1, 1, 0.1')",
    "bucket(rank(ts_std_dev(returns, 20)), range='0.1, 1, 0.1')",
    "bucket(rank(close * volume), range='0.1, 1, 0.1')",
)

COMMON_GROUP_SET = set(COMMON_GROUPS)

# Region-specific group pools copied from machine_lib.group_factory.  They are
# opt-in because the current account may not have every field in every region.
REGION_GROUPS: dict[str, tuple[str, ...]] = {
    "USA": (
        "pv13_h_min2_3000_sector",
        "pv13_r2_min20_3000_sector",
        "pv13_r2_min2_3000_sector",
        "pv13_h_min2_focused_pureplay_3000_sector",
        "sta1_top3000c50",
        "sta1_allc20",
        "sta1_allc10",
        "sta1_top3000c20",
        "sta1_allc5",
        "sta2_top3000_fact3_c50",
        "sta2_top3000_fact4_c20",
        "sta2_top3000_fact4_c10",
        "mdl10_group_name",
    ),
    "EUR": (
        "pv13_5_sector",
        "pv13_2_sector",
        "pv13_v3_3l_scibr",
        "pv13_v3_2l_scibr",
        "pv13_2l_scibr",
        "pv13_52_sector",
        "pv13_v3_6l_scibr",
        "pv13_v3_4l_scibr",
        "pv13_v3_1l_scibr",
        "sta1_allc10",
        "sta1_allc2",
        "sta1_top1200c2",
        "sta1_allc20",
        "sta1_top1200c10",
        "sta2_top1200_fact3_c50",
        "sta2_top1200_fact3_c20",
        "sta2_top1200_fact4_c50",
    ),
    "GLB": (
        "pv13_2_sector",
        "pv13_10_sector",
        "pv13_3l_scibr",
        "pv13_2l_scibr",
        "pv13_1l_scibr",
        "pv13_52_minvol_1m_all_delay_1_sector",
        "pv13_52_minvol_1m_sector",
        "sta1_allc20",
        "sta1_allc10",
        "sta1_allc50",
        "sta1_allc5",
        "sta2_all_fact4_c50",
        "sta2_all_fact4_c20",
        "sta2_all_fact3_c20",
        "sta2_all_fact4_c10",
    ),
    "ASI": (
        "pv13_20_minvol_1m_sector",
        "pv13_5_f3_g2_minvol_1m_sector",
        "pv13_10_f3_g2_minvol_1m_sector",
        "pv13_2_f4_g3_minvol_1m_sector",
        "pv13_10_minvol_1m_sector",
        "pv13_5_minvol_1m_sector",
        "sta1_allc50",
        "sta1_allc10",
        "sta1_minvol1mc50",
        "sta1_minvol1mc20",
        "sta1_minvol1m_normc20",
        "sta1_minvol1m_normc50",
    ),
    "CHN": (
        "pv13_h_min2_sector",
        "pv13_di_6l",
        "pv13_rcsed_6l",
        "pv13_di_5l",
        "pv13_di_4l",
        "pv13_di_3l",
        "pv13_di_2l",
        "pv13_di_1l",
        "pv13_parent",
        "pv13_level",
        "sta1_top3000c30",
        "sta1_top3000c20",
        "sta1_top3000c10",
        "sta1_top3000c2",
        "sta1_top3000c5",
        "sta2_top3000_fact4_c10",
        "sta2_top2000_fact4_c50",
        "sta2_top3000_fact3_c20",
    ),
    "HKG": (
        "pv13_10_f3_g2_minvol_1m_sector",
        "pv13_10_minvol_1m_sector",
        "pv13_20_minvol_1m_sector",
        "pv13_2_minvol_1m_sector",
        "pv13_5_minvol_1m_sector",
        "pv13_1l_scibr",
        "pv13_3l_scibr",
        "pv13_2l_scibr",
        "pv13_4l_scibr",
        "pv13_5l_scibr",
        "sta1_allc50",
        "sta1_allc5",
        "sta1_allxjp_513_c20",
        "sta1_top2000xjp_513_c5",
        "sta2_all_xjp_513_all_fact4_c10",
        "sta2_top2000_xjp_513_top2000_fact3_c10",
        "sta2_allfactor_xjp_513_13",
        "sta2_top2000_xjp_513_top2000_fact3_c20",
    ),
    "TWN": (
        "pv13_2_minvol_1m_sector",
        "pv13_20_minvol_1m_sector",
        "pv13_10_minvol_1m_sector",
        "pv13_5_minvol_1m_sector",
        "pv13_10_f3_g2_minvol_1m_sector",
        "pv13_5_f3_g2_minvol_1m_sector",
        "pv13_2_f4_g3_minvol_1m_sector",
        "sta1_allc50",
        "sta1_allxjp_513_c50",
        "sta1_allxjp_513_c20",
        "sta1_allxjp_513_c2",
        "sta1_allc20",
        "sta1_allxjp_513_c5",
        "sta1_allxjp_513_c10",
        "sta1_allc2",
        "sta1_allc5",
        "sta2_allfactor_xjp_513_0",
        "sta2_all_xjp_513_all_fact3_c20",
        "sta2_all_xjp_513_all_fact4_c20",
        "sta2_all_xjp_513_all_fact4_c50",
    ),
    "KOR": (
        "pv13_10_f3_g2_minvol_1m_sector",
        "pv13_5_minvol_1m_sector",
        "pv13_5_f3_g2_minvol_1m_sector",
        "pv13_2_minvol_1m_sector",
        "pv13_20_minvol_1m_sector",
        "pv13_2_f4_g3_minvol_1m_sector",
        "sta1_allc20",
        "sta1_allc50",
        "sta1_allc2",
        "sta1_allc10",
        "sta1_minvol1mc50",
        "sta1_allxjp_513_c10",
        "sta1_top2000xjp_513_c50",
        "sta2_all_xjp_513_all_fact1_c50",
        "sta2_top2000_xjp_513_top2000_fact2_c50",
        "sta2_all_xjp_513_all_fact4_c50",
        "sta2_all_xjp_513_all_fact4_c5",
    ),
    "JPN": (
        "pv13_2_minvol_1m_sector",
        "pv13_2_f4_g3_minvol_1m_sector",
        "pv13_10_minvol_1m_sector",
        "pv13_10_f3_g2_minvol_1m_sector",
        "pv13_all_delay_1_parent",
        "pv13_all_delay_1_level",
        "sta1_alljpn_513_c5",
        "sta1_alljpn_513_c50",
        "sta1_alljpn_513_c2",
        "sta1_alljpn_513_c20",
        "sta2_top2000_jpn_513_top2000_fact3_c20",
        "sta2_all_jpn_513_all_fact1_c5",
        "sta2_allfactor_jpn_513_9",
        "sta2_all_jpn_513_all_fact1_c10",
    ),
    "AMR": (
        "pv13_4l_scibr",
        "pv13_1l_scibr",
        "pv13_hierarchy_min51_f1_sector",
        "pv13_hierarchy_min2_600_sector",
        "pv13_r2_min2_sector",
        "pv13_h_min20_600_sector",
    ),
}

GENERIC_OPEN_EVENTS: tuple[str, ...] = (
    "ts_arg_max(volume, 5) == 0",
    "ts_corr(close, volume, 20) < 0",
    "ts_corr(close, volume, 5) < 0",
    "ts_mean(volume, 10) > ts_mean(volume, 60)",
    "group_rank(ts_std_dev(returns, 60), sector) > 0.7",
    "ts_zscore(returns, 60) > 2",
    "ts_arg_min(volume, 5) > 3",
    "ts_std_dev(returns, 5) > ts_std_dev(returns, 20)",
    "ts_arg_max(close, 5) == 0",
    "ts_arg_max(close, 20) == 0",
    "ts_corr(close, volume, 5) > 0",
    "ts_corr(close, volume, 5) > 0.3",
    "ts_corr(close, volume, 5) > 0.5",
    "ts_corr(close, volume, 20) > 0",
    "ts_corr(close, volume, 20) > 0.3",
    "ts_corr(close, volume, 20) > 0.5",
    "ts_regression(returns, ts_step(20), 20, lag=0, rettype=2) > 0",
    "ts_regression(returns, ts_step(5), 5, lag=0, rettype=2) > 0",
)

FIELD_OPEN_EVENTS: tuple[str, ...] = (
    "ts_regression(returns, {f}, 5, lag=0, rettype=2) > 0",
    "ts_regression(returns, {f}, 20, lag=0, rettype=2) > 0",
)

EXIT_EVENTS: tuple[str, ...] = ("abs(returns) > 0.1", "-1")

COMMON_MARKET_FIELDS = {
    "assets",
    "cap",
    "close",
    "country",
    "currency",
    "debt",
    "exchange",
    "high",
    "industry",
    "low",
    "market",
    "open",
    "region",
    "returns",
    "sector",
    "subindustry",
    "volume",
    "vwap",
}

FALLBACK_OPERATORS = (
    set(BASIC_OPS)
    | set(TS_OPS)
    | {item[0] for item in PARAM_OPS}
    | set(GROUP_OPS)
    | set(GROUP_STATS)
    | set(COMPARE_OPS)
    | set(OUTER_TS_OPS)
    | {
        "abs",
        "add",
        "bucket",
        "densify",
        "divide",
        "group_cartesian_product",
        "rank",
        "subtract",
        "trade_when",
        "ts_backfill",
        "ts_corr",
        "ts_covariance",
        "ts_regression",
        "ts_step",
        "vec_avg",
        "vec_sum",
    }
)

# Mechanism labels are used in the candidate hypothesis for auditability.
MECHANISM_BONUS: dict[str, float] = {
    "level": 0.8,
    "revision": 1.25,
    "dispersion": 1.05,
    "regime": 1.15,
    "relative": 1.10,
    "residual": 1.20,
    "pair": 1.10,
    "ladder": 1.15,
}


@dataclass(frozen=True)
class GeneratorSpec:
    name: str
    stage: str
    description: str
    mechanism: str
    default: bool = True


GENERATORS: tuple[GeneratorSpec, ...] = (
    GeneratorSpec(
        "first_order",
        "first_order",
        "Basic and time-series operators over one field (Alpha Machine first_order_factory).",
        "level",
    ),
    GeneratorSpec(
        "first_order_param",
        "first_order",
        "Parameterised time-series operators (ts_moment, ts_percentage, ...).",
        "revision",
    ),
    GeneratorSpec(
        "order_ladder",
        "first_order",
        "Time-series vs cross-sectional operator ladder: order 1, then a complementary wrap up to order 3.",
        "ladder",
    ),
    GeneratorSpec(
        "group",
        "second_order",
        "Group rank/zscore/neutralize over a research seed expression.",
        "relative",
    ),
    GeneratorSpec(
        "trade_when",
        "third_order",
        "Regime switch around a research seed expression (Alpha Machine trade_when_factory).",
        "regime",
    ),
    GeneratorSpec(
        "pair",
        "second_order",
        "Cross-field spread, correlation and covariance expressions.",
        "pair",
    ),
    GeneratorSpec(
        "group_compare",
        "second_order",
        "Inline analyst group_compare/residual template from templates.json.",
        "residual",
    ),
    GeneratorSpec(
        "vector",
        "first_order",
        "VECTOR fields reduced with vec_avg/vec_sum before first-order operators.",
        "level",
        default=False,
    ),
)

GENERATOR_NAMES: tuple[str, ...] = tuple(item.name for item in GENERATORS)
DEFAULT_GENERATORS: tuple[str, ...] = tuple(
    item.name for item in GENERATORS if item.default
)
_GENERATOR_BY_NAME = {item.name: item for item in GENERATORS}


def list_generators() -> list[dict[str, Any]]:
    """Return the public generator catalog as plain dictionaries."""
    return [
        {
            "name": item.name,
            "stage": item.stage,
            "description": item.description,
            "mechanism": item.mechanism,
            "default": item.default,
        }
        for item in GENERATORS
    ]


# ---------------------------------------------------------------------------
# helpers


def _format_param(value: float | int) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return f"{value:g}" if isinstance(value, float) else str(value)


def _settings_key(settings: dict[str, Any]) -> str:
    return canonical_json(settings)


def _normalise_names(names: Sequence[str] | None) -> list[str]:
    if not names:
        return list(DEFAULT_GENERATORS)
    result: list[str] = []
    for name in names:
        value = str(name or "").strip()
        if value and value in _GENERATOR_BY_NAME and value not in result:
            result.append(value)
    return result


def _field_score(field: dict[str, Any]) -> float:
    try:
        return float(field.get("score") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _rank_fields(
    fields: Sequence[dict[str, Any]],
    focus_fields: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for field in fields or []:
        field_id = str(field.get("id") or "").strip()
        if not field_id:
            continue
        by_id[field_id] = dict(field)
    if focus_fields:
        focused: list[dict[str, Any]] = []
        for raw in focus_fields:
            field_id = str(raw or "").strip()
            if not field_id:
                continue
            focused.append(by_id.get(field_id) or {"id": field_id, "score": 0.4})
        if focused:
            return focused
    return sorted(by_id.values(), key=_field_score, reverse=True)


def _seed_field_id(
    expression: str,
    dataset_fields: set[str],
    known_operators: set[str] | None = None,
) -> str | None:
    found = identifiers(expression) & dataset_fields if dataset_fields else set()
    if len(found) == 1:
        return next(iter(found))
    fallback = expression_fields(expression, set(known_operators or ())) - COMMON_MARKET_FIELDS
    return next(iter(fallback)) if len(fallback) == 1 else None


def _count_operators(expression: str, known_operators: set[str]) -> int:
    """Unique operators for general generation.

    The Power Pool rule counts total operators including repeats; that stricter
    check lives in ``research.themes.power_pool_shape`` and only filters
    theme-shaped candidates. Non-PP research may legitimately exceed it.
    """
    return len(identifiers(expression) & known_operators)


def _count_fields(
    expression: str,
    known_operators: set[str],
    dataset_fields: set[str],
) -> int:
    fields = expression_fields(expression, known_operators)
    if dataset_fields:
        fields = fields - (COMMON_MARKET_FIELDS - dataset_fields)
    else:
        fields = fields - COMMON_MARKET_FIELDS
    return len(fields)


def _feedback_bonus(generator: str, feedback: dict[str, Any] | None) -> float:
    """Bias generator choice using the dataset's actual check failures."""
    if not feedback:
        return 0.0
    counts = {
        str(key).upper(): int(value or 0)
        for key, value in (feedback.get("failure_counts") or {}).items()
    }
    if not counts:
        return 0.0
    bonus = 0.0
    if counts.get("LOW_SHARPE"):
        bonus += 0.15 if generator in {"first_order", "first_order_param"} else 0.0
    if counts.get("LOW_FITNESS"):
        bonus += 0.10 if generator in {"group", "trade_when"} else 0.0
    if counts.get("HIGH_TURNOVER"):
        bonus += 0.20 if generator in {"group", "trade_when"} else 0.0
        if generator == "first_order":
            bonus -= 0.15
    if counts.get("LOW_SUB_UNIVERSE_SHARPE"):
        bonus += 0.20 if generator == "group" else 0.0
    if counts.get("CONCENTRATED_WEIGHT"):
        bonus += 0.15 if generator in {"group", "pair"} else 0.0
    if counts.get("PROD_CORRELATION"):
        bonus += 0.25 if generator in {"group_compare", "trade_when"} else 0.0
        if generator == "first_order":
            bonus -= 0.20
    return bonus


def _interleave(groups: Iterable[Sequence[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    """Round-robin merge so one large generator cannot starve the others."""
    iterators = [iter(group) for group in groups if group]
    result: list[dict[str, Any]] = []
    while iterators and len(result) < limit:
        exhausted: list[Any] = []
        for iterator in iterators:
            if len(result) >= limit:
                break
            try:
                result.append(next(iterator))
            except StopIteration:
                exhausted.append(iterator)
        for iterator in exhausted:
            iterators.remove(iterator)
    return result


def _prune(
    pool: list[dict[str, Any]],
    *,
    limit: int,
    per_field: int,
    per_family: int,
    per_pattern: int,
    per_generator: int,
) -> list[dict[str, Any]]:
    """Select a diverse batch rather than near-duplicates of one idea."""
    field_ids = {str(item.get("field_id") or "") for item in pool if item.get("field_id")}
    bulk_combo_cap = 3
    if field_ids:
        target_fields = min(len(field_ids), limit)
        if len(field_ids) < limit:
            per_field = max(
                per_field,
                (limit + max(1, target_fields) - 1) // max(1, target_fields),
            )
        if limit > 50:
            bulk_combo_cap = max(
                3,
                (limit + max(1, len(field_ids)) - 1) // max(1, len(field_ids)),
            )
    if limit > 50:
        active_generators = len(
            {str(item.get("generator") or "") for item in pool if item.get("generator")}
        )
        active_patterns = len(
            {str(item.get("pattern") or "") for item in pool if item.get("pattern")}
        )
        per_generator = max(
            per_generator,
            (limit + max(1, active_generators) - 1) // max(1, active_generators),
        )
        per_pattern = max(
            per_pattern,
            (limit + max(1, active_patterns) - 1) // max(1, active_patterns),
        )
        per_family = max(per_family, (limit + 19) // 20)
    pool.sort(key=lambda item: item["score"], reverse=True)
    field_counts: dict[str, int] = {}
    family_counts: dict[str, int] = {}
    pattern_counts: dict[str, int] = {}
    generator_counts: dict[str, int] = {}
    combo_counts: dict[tuple[str, str], int] = {}
    selected: list[dict[str, Any]] = []
    selected_ids: set[int] = set()

    def try_add(
        item: dict[str, Any],
        *,
        combo_cap: int,
        family_cap: int | None,
        pattern_cap: int | None,
        generator_cap: int | None,
    ) -> bool:
        field_id = str(item.get("field_id") or "")
        family = str(item.get("family") or "")
        pattern = str(item.get("pattern") or "")
        generator = str(item.get("generator") or "")
        combo = (field_id, pattern)
        if id(item) in selected_ids:
            return False
        if field_id and field_counts.get(field_id, 0) >= per_field:
            return False
        if combo_counts.get(combo, 0) >= combo_cap:
            return False
        if pattern_cap is not None and pattern and pattern_counts.get(pattern, 0) >= pattern_cap:
            return False
        if family_cap is not None and family and family_counts.get(family, 0) >= family_cap:
            return False
        if generator_cap is not None and generator and generator_counts.get(generator, 0) >= generator_cap:
            return False
        if field_id:
            field_counts[field_id] = field_counts.get(field_id, 0) + 1
        if family:
            family_counts[family] = family_counts.get(family, 0) + 1
        if pattern:
            pattern_counts[pattern] = pattern_counts.get(pattern, 0) + 1
        if generator:
            generator_counts[generator] = generator_counts.get(generator, 0) + 1
        combo_counts[combo] = combo_counts.get(combo, 0) + 1
        selected.append(item)
        selected_ids.add(id(item))
        return True

    # Reserve one slot for every requested generator so a high-scoring
    # residual/regime expression cannot crowd out first-order breadth.
    generator_order = list(dict.fromkeys(str(item.get("generator") or "") for item in pool))
    for generator in generator_order:
        if not generator:
            continue
        for item in pool:
            if str(item.get("generator") or "") != generator:
                continue
            if try_add(
                item,
                combo_cap=1,
                family_cap=None,
                pattern_cap=None,
                generator_cap=1,
            ):
                break
        if len(selected) >= limit:
            return selected

    for item in pool:
        if try_add(
            item,
            combo_cap=1,
            family_cap=per_family,
            pattern_cap=per_pattern,
            generator_cap=per_generator,
        ) and len(selected) >= limit:
            return selected
    for item in pool:
        if try_add(
            item,
            combo_cap=2,
            family_cap=per_family,
            pattern_cap=per_pattern,
            generator_cap=per_generator,
        ) and len(selected) >= limit:
            return selected
    for item in pool:
        if try_add(
            item,
            combo_cap=2,
            family_cap=None,
            pattern_cap=per_pattern + 1,
            generator_cap=per_generator + 1,
        ) and len(selected) >= limit:
            return selected
    for item in pool:
        if try_add(
            item,
            combo_cap=bulk_combo_cap,
            family_cap=None,
            pattern_cap=None,
            generator_cap=None,
        ) and len(selected) >= limit:
            return selected
    return selected


# ---------------------------------------------------------------------------
# generator stages


def _first_order_items(
    fields: Sequence[dict[str, Any]],
    *,
    settings: dict[str, Any],
    known_operators: set[str],
    dataset_fields: set[str],
    operator_specs: dict[str, Any] | None,
    windows: Sequence[int],
    max_operators: int,
    max_fields: int,
    dataset_id: str | None,
    rationale: str,
    generator: str = "first_order",
) -> list[dict[str, Any]]:
    per_field: list[list[dict[str, Any]]] = []
    for field in fields:
        field_id = str(field.get("id") or "")
        if not field_id:
            continue
        base = _field_score(field)
        items: list[dict[str, Any]] = []
        seen_local: set[str] = set()

        def add(expression: str, pattern: str, mechanism: str, bonus: float) -> None:
            normalized = normalize_expression(expression)
            if normalized in seen_local:
                return
            seen_local.add(normalized)
            item = _make_item(
                normalized,
                settings=settings,
                known_operators=known_operators,
                dataset_fields=dataset_fields,
                operator_specs=operator_specs,
                max_operators=max_operators,
                max_fields=max_fields,
                generator=generator,
                pattern=pattern,
                mechanism=mechanism,
                field_id=field_id,
                score=base + bonus,
                dataset_id=dataset_id,
                rationale=rationale,
            )
            if item:
                items.append(item)

        if generator == "first_order":
            add(field_id, "raw", "level", 0.25)
            for op in BASIC_OPS:
                add(f"{op}({field_id})", op, "level", 0.6)
            for op in TS_OPS:
                bonus = 1.15 if op in {"ts_delta", "ts_zscore", "ts_rank"} else 0.85
                for window in windows:
                    add(
                        f"{op}({field_id}, {window})",
                        op,
                        "revision" if op in {"ts_delta", "ts_zscore"} else "level",
                        bonus,
                    )
        else:
            for op, param, values in PARAM_OPS:
                for window in COMP_WINDOWS:
                    for value in values:
                        add(
                            f"{op}({field_id}, {window}, {param}={_format_param(value)})",
                            op,
                            "revision",
                            1.0,
                        )
        per_field.append(items)
    return _interleave(per_field, 5000)


def _order_ladder_items(
    fields: Sequence[dict[str, Any]],
    *,
    settings: dict[str, Any],
    known_operators: set[str],
    dataset_fields: set[str],
    operator_specs: dict[str, Any] | None,
    windows: Sequence[int],
    max_operators: int,
    max_fields: int,
    dataset_id: str | None,
    rationale: str,
    max_order: int = 1,
) -> list[dict[str, Any]]:
    """Build an explicit time-series / cross-sectional operator ladder.

    Order 1 tests the field with a single operator. Order 2 wraps the first
    signal with the complementary class, and order 3 adds a group transform.
    By default only order 1 is generated: it is a cheap probe, while order 2/3
    expansion is reserved for fields that already showed a signal.
    """
    ladder_windows = tuple(int(value) for value in (windows or (22, 66)) if int(value) > 0)[:2]
    if not ladder_windows:
        ladder_windows = (22, 66)
    per_field: list[list[dict[str, Any]]] = []
    for field in fields:
        field_id = str(field.get("id") or "")
        if not field_id:
            continue
        base = _field_score(field)
        items: list[dict[str, Any]] = []
        seen_local: set[str] = set()

        def add(expression: str, pattern: str, bonus: float) -> None:
            normalized = normalize_expression(expression)
            if normalized in seen_local:
                return
            seen_local.add(normalized)
            item = _make_item(
                normalized,
                settings=settings,
                known_operators=known_operators,
                dataset_fields=dataset_fields,
                operator_specs=operator_specs,
                max_operators=max_operators,
                max_fields=max_fields,
                generator="order_ladder",
                pattern=pattern,
                mechanism="ladder",
                field_id=field_id,
                score=base + bonus,
                dataset_id=dataset_id,
                rationale=rationale,
                priority=58,
            )
            if item:
                items.append(item)

        for window in ladder_windows:
            ts = f"ts_zscore({field_id}, {window})"
            ts_rank = f"ts_rank({field_id}, {window})"
            # Order 1: single time-series or cross-sectional operator.
            add(ts, f"order1_ts:{window}", 1.25)
            add(ts_rank, f"order1_ts_rank:{window}", 1.05)
            add(f"rank({field_id})", "order1_cs:rank", 1.05)
            add(f"zscore({field_id})", "order1_cs:zscore", 0.95)
            # Order 2: wrap with the complementary class.
            if max_order >= 2:
                add(f"rank({ts})", f"order2_cs(ts):{window}", 1.35)
                add(f"ts_zscore(rank({field_id}), {window})", f"order2_ts(cs):{window}", 1.35)
                add(f"group_rank({ts}, sector)", f"order2_group(ts):{window}", 1.30)
            # Order 3: add the remaining transform layer.
            if max_order >= 3:
                add(
                    f"group_rank(ts_zscore(rank({field_id}), {window}), sector)",
                    f"order3_group(ts(cs)):{window}",
                    1.45,
                )
                add(
                    f"ts_zscore(group_rank({ts_rank}, industry), {window})",
                    f"order3_ts(group(ts)):{window}",
                    1.45,
                )
        per_field.append(items)
    return _interleave(per_field, 5000)


def _vector_items(
    fields: Sequence[dict[str, Any]],
    *,
    settings: dict[str, Any],
    known_operators: set[str],
    dataset_fields: set[str],
    operator_specs: dict[str, Any] | None,
    windows: Sequence[int],
    max_operators: int,
    max_fields: int,
    dataset_id: str | None,
    rationale: str,
) -> list[dict[str, Any]]:
    vector_fields = [field for field in fields if str(field.get("type") or "").upper() == "VECTOR"]
    if not vector_fields:
        return []
    per_field: list[list[dict[str, Any]]] = []
    for field in vector_fields:
        field_id = str(field.get("id") or "")
        if not field_id:
            continue
        base = _field_score(field)
        items: list[dict[str, Any]] = []
        for reducer in ("vec_avg", "vec_sum"):
            reduced = f"{reducer}({field_id})"
            item = _make_item(
                reduced,
                settings=settings,
                known_operators=known_operators,
                dataset_fields=dataset_fields,
                operator_specs=operator_specs,
                max_operators=max_operators,
                max_fields=max_fields,
                generator="vector",
                pattern=reducer,
                mechanism="level",
                field_id=field_id,
                score=base + 0.7,
                dataset_id=dataset_id,
                rationale=rationale,
            )
            if item:
                items.append(item)
            for op in ("ts_zscore", "ts_rank", "ts_delta"):
                for window in windows:
                    item = _make_item(
                        f"{op}({reduced}, {window})",
                        settings=settings,
                        known_operators=known_operators,
                        dataset_fields=dataset_fields,
                        operator_specs=operator_specs,
                        max_operators=max_operators,
                        max_fields=max_fields,
                        generator="vector",
                        pattern=op,
                        mechanism="revision" if op == "ts_delta" else "level",
                        field_id=field_id,
                        score=base + 1.0,
                        dataset_id=dataset_id,
                        rationale=rationale,
                    )
                    if item:
                        items.append(item)
        per_field.append(items)
    return _interleave(per_field, 3000)


def _group_items(
    seeds: Sequence[dict[str, Any]],
    groups: Sequence[str],
    *,
    settings: dict[str, Any],
    known_operators: set[str],
    dataset_fields: set[str],
    operator_specs: dict[str, Any] | None,
    max_operators: int,
    max_fields: int,
    dataset_id: str | None,
    rationale: str,
) -> list[dict[str, Any]]:
    per_seed: list[list[dict[str, Any]]] = []
    for seed in seeds:
        expression = str(seed.get("expression") or "")
        if not expression:
            continue
        seed_score = float(seed.get("score") or 0.0)
        field_id = seed.get("field_id")
        items: list[dict[str, Any]] = []
        for op in GROUP_OPS:
            for group in groups:
                item = _make_item(
                    f"{op}({expression}, {group})",
                    settings=settings,
                    known_operators=known_operators,
                    dataset_fields=dataset_fields,
                    operator_specs=operator_specs,
                    max_operators=max_operators,
                    max_fields=max_fields,
                    generator="group",
                    pattern=f"group:{op}",
                    mechanism="relative",
                    field_id=str(field_id or ""),
                    score=seed_score
                    + MECHANISM_BONUS["relative"]
                    + (0.08 if group not in COMMON_GROUP_SET else 0.0),
                    dataset_id=dataset_id,
                    rationale=rationale,
                    priority=55,
                )
                if item:
                    items.append(item)
        per_seed.append(items)
    return _interleave(per_seed, 5000)


def _trade_when_items(
    seeds: Sequence[dict[str, Any]],
    *,
    settings: dict[str, Any],
    known_operators: set[str],
    dataset_fields: set[str],
    operator_specs: dict[str, Any] | None,
    max_operators: int,
    max_fields: int,
    dataset_id: str | None,
    rationale: str,
) -> list[dict[str, Any]]:
    per_seed: list[list[dict[str, Any]]] = []
    for seed in seeds:
        expression = str(seed.get("expression") or "")
        if not expression:
            continue
        seed_score = float(seed.get("score") or 0.0)
        field_id = str(seed.get("field_id") or "")
        events = list(GENERIC_OPEN_EVENTS)
        if field_id:
            events.extend(event.format(f=field_id) for event in FIELD_OPEN_EVENTS)
        items: list[dict[str, Any]] = []
        for event in events:
            event_key = hashlib.sha1(event.encode("utf-8")).hexdigest()[:8]
            for exit_event in EXIT_EVENTS:
                item = _make_item(
                    f"trade_when({event}, {expression}, {exit_event})",
                    settings=settings,
                    known_operators=known_operators,
                    dataset_fields=dataset_fields,
                    operator_specs=operator_specs,
                    max_operators=max_operators,
                    max_fields=max_fields,
                    generator="trade_when",
                    pattern=f"trade_when:{event_key}",
                    mechanism="regime",
                    field_id=field_id,
                    score=seed_score + MECHANISM_BONUS["regime"],
                    dataset_id=dataset_id,
                    rationale=rationale,
                    priority=60,
                )
                if item:
                    items.append(item)
        per_seed.append(items)
    return _interleave(per_seed, 5000)


def _pair_items(
    fields: Sequence[dict[str, Any]],
    groups: Sequence[str],
    *,
    settings: dict[str, Any],
    known_operators: set[str],
    dataset_fields: set[str],
    operator_specs: dict[str, Any] | None,
    windows: Sequence[int],
    max_operators: int,
    max_fields: int,
    dataset_id: str | None,
    rationale: str,
) -> list[dict[str, Any]]:
    top = [str(field.get("id")) for field in fields[:6] if field.get("id")]
    per_pair: list[list[dict[str, Any]]] = []
    for index, first in enumerate(top):
        for second in top[index + 1 :]:
            pair_key = f"{first}+{second}"
            items: list[dict[str, Any]] = []
            for group in groups[:4]:
                for pattern, template, bonus in (
                    (
                        "pair_spread",
                        "group_rank(subtract(rank({f1}), rank({f2})), {g})",
                        1.15,
                    ),
                    (
                        "pair_neut",
                        "group_neutralize(subtract(rank({f1}), rank({f2})), {g})",
                        1.10,
                    ),
                ):
                    item = _make_item(
                        template.format(f1=first, f2=second, g=group),
                        settings=settings,
                        known_operators=known_operators,
                        dataset_fields=dataset_fields,
                        operator_specs=operator_specs,
                        max_operators=max_operators,
                        max_fields=max_fields,
                        generator="pair",
                        pattern=pattern,
                        mechanism="pair",
                        field_id=pair_key,
                        score=bonus,
                        dataset_id=dataset_id,
                        rationale=rationale,
                        priority=58,
                    )
                    if item:
                        items.append(item)
            item = _make_item(
                "divide(subtract({f1}, {f2}), add(abs({f1}), abs({f2})))".format(
                    f1=first, f2=second
                ),
                settings=settings,
                known_operators=known_operators,
                dataset_fields=dataset_fields,
                operator_specs=operator_specs,
                max_operators=max_operators,
                max_fields=max_fields,
                generator="pair",
                pattern="pair_scaled",
                mechanism="pair",
                field_id=pair_key,
                score=1.0,
                dataset_id=dataset_id,
                rationale=rationale,
                priority=58,
            )
            if item:
                items.append(item)
            for op in ("ts_corr", "ts_covariance"):
                for window in windows[:3]:
                    item = _make_item(
                        f"{op}({first}, {second}, {window})",
                        settings=settings,
                        known_operators=known_operators,
                        dataset_fields=dataset_fields,
                        operator_specs=operator_specs,
                        max_operators=max_operators,
                        max_fields=max_fields,
                        generator="pair",
                        pattern=op,
                        mechanism="pair",
                        field_id=pair_key,
                        score=1.05,
                        dataset_id=dataset_id,
                        rationale=rationale,
                        priority=58,
                    )
                    if item:
                        items.append(item)
            per_pair.append(items)
    return _interleave(per_pair, 5000)


def _group_compare_items(
    fields: Sequence[dict[str, Any]],
    groups: Sequence[str],
    *,
    settings: dict[str, Any],
    known_operators: set[str],
    dataset_fields: set[str],
    operator_specs: dict[str, Any] | None,
    max_operators: int,
    max_fields: int,
    dataset_id: str | None,
    rationale: str,
) -> list[dict[str, Any]]:
    simple_groups = [group for group in groups if group in {"industry", "subindustry", "sector", "exchange"}]
    if not simple_groups:
        simple_groups = ["industry", "subindustry", "sector"]
    per_field: list[list[dict[str, Any]]] = []
    for field in fields:
        field_id = str(field.get("id") or "")
        if not field_id:
            continue
        base = _field_score(field)
        items: list[dict[str, Any]] = []
        for group in simple_groups:
            gp = f"group_cartesian_product(country, {group})"
            for window in (20, 60):
                alpha = (
                    f"group_zscore(ts_zscore(ts_backfill({field_id}, 90), {window}), {gp})"
                )
                for stats in GROUP_STATS:
                    for compare in COMPARE_OPS:
                        for outer in OUTER_TS_OPS:
                            expression = (
                                f"{outer}(group_rank({compare}({alpha}, {stats}({alpha}, {gp})), {gp}), {window})"
                            )
                            item = _make_item(
                                expression,
                                settings=settings,
                                known_operators=known_operators,
                                dataset_fields=dataset_fields,
                                operator_specs=operator_specs,
                                max_operators=max_operators,
                                max_fields=max_fields,
                                generator="group_compare",
                                pattern=f"group_compare:{outer}",
                                mechanism="residual",
                                field_id=field_id,
                                score=base + MECHANISM_BONUS["residual"] + 0.15,
                                dataset_id=dataset_id,
                                rationale=rationale,
                                priority=50,
                            )
                            if item:
                                items.append(item)
        per_field.append(items)
    return _interleave(per_field, 5000)


def _make_item(
    expression: str,
    *,
    settings: dict[str, Any],
    known_operators: set[str],
    dataset_fields: set[str],
    operator_specs: dict[str, Any] | None,
    max_operators: int,
    max_fields: int,
    generator: str,
    pattern: str,
    mechanism: str,
    field_id: str,
    score: float,
    dataset_id: str | None,
    rationale: str,
    priority: int | None = None,
) -> dict[str, Any] | None:
    text = normalize_expression(expression)
    if not text:
        return None
    lint = lint_expression(text)
    if not lint.ok:
        return None
    operators = _count_operators(text, known_operators)
    if operators > max_operators:
        return None
    fields = _count_fields(text, known_operators, dataset_fields)
    if fields > max_fields:
        return None
    if operator_specs:
        errors = validate_arity(text, operator_specs)
        if errors:
            return None
    family = expression_family(text, known_operators)
    if priority is None:
        priority = 58 if generator in {"first_order", "first_order_param"} else 55
    hypothesis_parts = [
        f"generator={generator}",
        f"pattern={pattern}",
        f"mechanism={mechanism}",
    ]
    if dataset_id:
        hypothesis_parts.append(f"dataset={dataset_id}")
    if field_id:
        hypothesis_parts.append(f"field={field_id}")
    if rationale:
        hypothesis_parts.append(f"research={rationale}")
    return {
        "expression": text,
        "settings": dict(settings),
        "generator": generator,
        "pattern": pattern,
        "mechanism": mechanism,
        "dataset_id": dataset_id,
        "field_id": field_id or None,
        "family": family,
        "operators": operators,
        "fields": fields,
        "score": round(score - 0.03 * operators, 4),
        "priority": priority,
        "hypothesis": "; ".join(hypothesis_parts),
    }


# ---------------------------------------------------------------------------
# public API


def generate(
    *,
    fields: Sequence[dict[str, Any]] | None = None,
    seed_expressions: Sequence[str] | None = None,
    known_operators: set[str] | None = None,
    operator_specs: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    region: str = "USA",
    dataset_id: str | None = None,
    generators: Sequence[str] | None = None,
    focus_fields: Sequence[str] | None = None,
    rationale: str = "",
    limit: int = 8,
    pool_size: int = 600,
    per_field: int = 4,
    per_family: int = 3,
    per_pattern: int = 2,
    per_generator: int = 2,
    max_operators: int = 8,
    max_fields: int = 3,
    windows: Sequence[int] | None = None,
    extended_groups: bool = False,
    feedback: dict[str, Any] | None = None,
    history: Sequence[dict[str, Any]] | None = None,
    seed_per_field: int = 2,
    seed: int = 0,
    custom_priority: int | None = None,
    max_ladder_order: int = 1,
) -> list[dict[str, Any]]:
    """Expand research inputs into a pruned, diverse candidate batch.

    ``seed_expressions`` are the research-conditioned part: pass the current
    best/near-miss expressions or hypothesis implementations.  When they are
    absent, the best first-order expressions are used as second/third-order
    seeds, mirroring the Alpha Machine first -> group -> trade_when pipeline.
    """
    limit = max(1, min(int(limit), MAX_BATCH))
    windows = tuple(int(value) for value in (windows or WINDOWS) if int(value) > 0)
    if not windows:
        windows = WINDOWS
    settings = dict(settings or {})
    known_operators = set(known_operators or ())
    if not known_operators:
        known_operators = set(FALLBACK_OPERATORS)
    names = _normalise_names(generators)
    if not names:
        names = list(DEFAULT_GENERATORS)
    if len(names) == 1:
        # A single requested generator should not be throttled by the
        # mixed-batch generator cap.
        per_generator = max(per_generator, limit)

    ranked_fields = _rank_fields(fields or [], focus_fields)
    if ranked_fields:
        # Spread a small batch across fields instead of spending the whole
        # per-field cap on the two highest-scoring fields.  With few fields,
        # raise the cap so the requested limit is still reachable.
        target_fields = min(len(ranked_fields), limit)
        fair_share = max(1, (limit + target_fields - 1) // target_fields)
        if len(ranked_fields) >= limit:
            per_field = min(per_field, fair_share)
        else:
            per_field = max(per_field, fair_share)
    dataset_fields = {
        str(field.get("id")) for field in (fields or []) if field.get("id")
    }
    dataset_fields.update(
        str(field.get("id")) for field in ranked_fields if field.get("id")
    )

    groups: tuple[str, ...] = COMMON_GROUPS
    if extended_groups:
        groups = groups + REGION_GROUPS.get(str(region or "USA").upper(), ())

    feedback_bonus = {
        name: _feedback_bonus(name, feedback) for name in names
    }

    explicit_seeds: list[dict[str, Any]] = []
    for expression in seed_expressions or []:
        text = normalize_expression(expression)
        if not text or not lint_expression(text).ok:
            continue
        explicit_seeds.append(
            {
                "expression": text,
                "field_id": _seed_field_id(text, dataset_fields, known_operators) or "",
                "score": 1.0,
                "source": "research_seed",
            }
        )

    generated: dict[str, list[dict[str, Any]]] = {}
    auto_seeds: list[dict[str, Any]] = []

    if "first_order" in names:
        items = _first_order_items(
            ranked_fields,
            settings=settings,
            known_operators=known_operators,
            dataset_fields=dataset_fields,
            operator_specs=operator_specs,
            windows=windows,
            max_operators=max_operators,
            max_fields=max_fields,
            dataset_id=dataset_id,
            rationale=rationale,
            generator="first_order",
        )
        for item in items:
            item["score"] += feedback_bonus.get("first_order", 0.0)
        generated["first_order"] = items
        auto_seeds.extend(_pick_seeds(items, seed_per_field))

    if "first_order_param" in names:
        items = _first_order_items(
            ranked_fields,
            settings=settings,
            known_operators=known_operators,
            dataset_fields=dataset_fields,
            operator_specs=operator_specs,
            windows=COMP_WINDOWS,
            max_operators=max_operators,
            max_fields=max_fields,
            dataset_id=dataset_id,
            rationale=rationale,
            generator="first_order_param",
        )
        for item in items:
            item["score"] += feedback_bonus.get("first_order_param", 0.0)
        generated["first_order_param"] = items
        auto_seeds.extend(_pick_seeds(items, max(1, seed_per_field - 1)))

    if "order_ladder" in names:
        items = _order_ladder_items(
            ranked_fields,
            settings=settings,
            known_operators=known_operators,
            dataset_fields=dataset_fields,
            operator_specs=operator_specs,
            windows=windows,
            max_operators=max_operators,
            max_fields=max_fields,
            dataset_id=dataset_id,
            rationale=rationale,
            max_order=max_ladder_order,
        )
        for item in items:
            item["score"] += feedback_bonus.get("order_ladder", 0.0)
        generated["order_ladder"] = items
        auto_seeds.extend(_pick_seeds(items, max(1, seed_per_field)))

    if "vector" in names:
        items = _vector_items(
            ranked_fields,
            settings=settings,
            known_operators=known_operators,
            dataset_fields=dataset_fields,
            operator_specs=operator_specs,
            windows=windows,
            max_operators=max_operators,
            max_fields=max_fields,
            dataset_id=dataset_id,
            rationale=rationale,
        )
        generated["vector"] = items

    seeds = explicit_seeds + auto_seeds
    if "group" in names and seeds:
        items = _group_items(
            seeds,
            groups,
            settings=settings,
            known_operators=known_operators,
            dataset_fields=dataset_fields,
            operator_specs=operator_specs,
            max_operators=max_operators,
            max_fields=max_fields,
            dataset_id=dataset_id,
            rationale=rationale,
        )
        for item in items:
            item["score"] += feedback_bonus.get("group", 0.0)
        generated["group"] = items

    if "trade_when" in names and seeds:
        items = _trade_when_items(
            seeds,
            settings=settings,
            known_operators=known_operators,
            dataset_fields=dataset_fields,
            operator_specs=operator_specs,
            max_operators=max_operators,
            max_fields=max_fields,
            dataset_id=dataset_id,
            rationale=rationale,
        )
        for item in items:
            item["score"] += feedback_bonus.get("trade_when", 0.0)
        generated["trade_when"] = items

    if "pair" in names:
        items = _pair_items(
            ranked_fields,
            groups,
            settings=settings,
            known_operators=known_operators,
            dataset_fields=dataset_fields,
            operator_specs=operator_specs,
            windows=windows,
            max_operators=max_operators,
            max_fields=max_fields,
            dataset_id=dataset_id,
            rationale=rationale,
        )
        for item in items:
            item["score"] += feedback_bonus.get("pair", 0.0)
        generated["pair"] = items

    if "group_compare" in names:
        items = _group_compare_items(
            ranked_fields,
            groups,
            settings=settings,
            known_operators=known_operators,
            dataset_fields=dataset_fields,
            operator_specs=operator_specs,
            max_operators=max_operators,
            max_fields=max_fields,
            dataset_id=dataset_id,
            rationale=rationale,
        )
        for item in items:
            item["score"] += feedback_bonus.get("group_compare", 0.0)
        generated["group_compare"] = items

    if custom_priority is not None:
        for items in generated.values():
            for item in items:
                item["priority"] = int(custom_priority)

    pool = _interleave(
        [generated.get(name, []) for name in names],
        min(max(int(pool_size), limit * 3), 20000),
    )
    # Deduplicate across generators after feedback scoring.
    seen: set[tuple[str, str]] = set()
    unique: list[dict[str, Any]] = []
    for item in pool:
        key = (item["expression"], _settings_key(item["settings"]))
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)

    history_families = {
        str(entry.get("family") or "")
        for entry in (history or [])
        if entry.get("family")
    }
    if history_families:
        for item in unique:
            if item["family"] in history_families:
                item["score"] = round(float(item["score"]) - 0.35, 4)
    if seed:
        rng = random.Random(int(seed))
        for item in unique:
            item["score"] = round(float(item["score"]) + rng.uniform(-0.12, 0.12), 4)

    return _prune(
        unique,
        limit=limit,
        per_field=per_field,
        per_family=per_family,
        per_pattern=per_pattern,
        per_generator=per_generator,
    )


def _pick_seeds(items: Sequence[dict[str, Any]], per_field: int) -> list[dict[str, Any]]:
    """Pick the strongest first-order expressions per field as next-stage seeds."""
    if per_field <= 0:
        return []
    picked: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for item in sorted(items, key=lambda value: value["score"], reverse=True):
        field_id = str(item.get("field_id") or "")
        if not field_id or counts.get(field_id, 0) >= per_field:
            continue
        counts[field_id] = counts.get(field_id, 0) + 1
        picked.append(
            {
                "expression": item["expression"],
                "field_id": field_id,
                "score": float(item["score"]),
                "source": "auto_seed",
            }
        )
    return picked


def make_candidate(expression: str, **kwargs: Any) -> dict[str, Any] | None:
    """Public wrapper for callers that render their own template."""
    return _make_item(expression, **kwargs)


def select_candidates(pool: list[dict[str, Any]], **kwargs: Any) -> list[dict[str, Any]]:
    """Public wrapper around the diversity prune used by :func:`generate`."""
    return _prune(pool, **kwargs)
