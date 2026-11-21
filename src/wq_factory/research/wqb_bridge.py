"""Optional bridge to the third-party ``wqb`` BRAIN client.

``wqb`` is useful for filtered dataset/field search, platform alpha filtering
and alpha property patches. It is not a replacement for the factory kernel:
the factory still owns the local queue, quota accounting, multi-simulation
child tracking, Power Pool and SuperAlpha rules.
"""

from __future__ import annotations

import threading
from typing import Any

from ..config import Config
from ..logging import get_logger
from ..platform.auth import load_credentials

logger = get_logger("research.wqb_bridge")

_local = threading.local()


def available() -> bool:
    try:
        import wqb  # noqa: F401
    except ImportError:
        return False
    return True


def _session(config: Config):
    try:
        import wqb
    except ImportError as exc:
        raise RuntimeError(
            "wqb is not installed; run `pip install wqb` to use this helper"
        ) from exc
    session = getattr(_local, "session", None)
    if session is None:
        credentials = load_credentials(config.credentials_path)
        session = wqb.WQBSession((credentials.email, credentials.password))
        _local.session = session
    return session


def _json_results(response: Any) -> list[dict[str, Any]]:
    if response is None:
        return []
    try:
        payload = response.json()
    except ValueError:
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        return [item for item in payload.get("results") or [] if isinstance(item, dict)]
    return []


def search_datasets(
    config: Config,
    *,
    region: str,
    delay: int,
    universe: str,
    category: str | None = None,
    search: str | None = None,
    theme: bool | None = None,
    min_coverage: float | None = None,
    max_alpha_count: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Filtered dataset search; returns platform dataset rows."""
    import wqb

    kwargs: dict[str, Any] = {"limit": max(1, int(limit)), "order": "-valueScore"}
    if category:
        kwargs["category"] = category
    if search:
        kwargs["search"] = search
    if theme is not None:
        kwargs["theme"] = theme
    if min_coverage is not None:
        kwargs["coverage"] = wqb.FilterRange.from_str(f"[{float(min_coverage)}, inf)")
    if max_alpha_count is not None:
        kwargs["alpha_count"] = wqb.FilterRange.from_str(
            f"(-inf, {int(max_alpha_count)}]"
        )
    response = _session(config).search_datasets_limited(
        region, int(delay), universe, **kwargs
    )
    rows = _json_results(response)
    for row in rows:
        row.setdefault("region", region)
        row.setdefault("delay", delay)
        row.setdefault("universe", universe)
    return rows


def search_fields(
    config: Config,
    *,
    region: str,
    delay: int,
    universe: str,
    search: str | None = None,
    dataset_id: str | None = None,
    field_type: str = "MATRIX",
    min_coverage: float | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Filtered field search; returns platform data-field rows."""
    import wqb

    kwargs: dict[str, Any] = {
        "type": field_type,
        "limit": max(1, int(limit)),
        "order": "-coverage",
    }
    if search:
        kwargs["search"] = search
    if dataset_id:
        kwargs["dataset_id"] = dataset_id
    if min_coverage is not None:
        kwargs["coverage"] = wqb.FilterRange.from_str(f"[{float(min_coverage)}, inf)")
    response = _session(config).search_fields_limited(
        region, int(delay), universe, **kwargs
    )
    return _json_results(response)


def filter_alphas(
    config: Config,
    *,
    status: str = "UNSUBMITTED",
    region: str | None = None,
    delay: int | None = None,
    universe: str | None = None,
    min_sharpe: float | None = None,
    min_fitness: float | None = None,
    max_turnover: float | None = None,
    order: str = "-dateCreated",
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Filter the platform alpha history with ranges."""
    import wqb

    kwargs: dict[str, Any] = {
        "status": status,
        "limit": max(1, int(limit)),
        "order": order,
    }
    if region:
        kwargs["region"] = region
    if delay is not None:
        kwargs["delay"] = int(delay)
    if universe:
        kwargs["universe"] = universe
    if min_sharpe is not None:
        kwargs["sharpe"] = wqb.FilterRange.from_str(f"[{float(min_sharpe)}, inf)")
    if min_fitness is not None:
        kwargs["fitness"] = wqb.FilterRange.from_str(f"[{float(min_fitness)}, inf)")
    if max_turnover is not None:
        kwargs["turnover"] = wqb.FilterRange.from_str(f"(-inf, {float(max_turnover)}]")
    response = _session(config).filter_alphas_limited(**kwargs)
    return _json_results(response)


def patch_alpha(
    config: Config,
    alpha_id: str,
    *,
    tags: list[str] | None = None,
    description: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """Patch tags/description/name on a platform alpha."""
    kwargs: dict[str, Any] = {}
    if tags is not None:
        kwargs["tags"] = tags
    if description is not None:
        kwargs["regular_description"] = description
    if name is not None:
        kwargs["name"] = name
    if not kwargs:
        return {"ok": False, "error": "no properties supplied"}
    response = _session(config).patch_properties(alpha_id, **kwargs)
    return {
        "ok": bool(response is not None and getattr(response, "ok", False)),
        "status": getattr(response, "status_code", None),
        "body": getattr(response, "text", "")[:500],
    }
