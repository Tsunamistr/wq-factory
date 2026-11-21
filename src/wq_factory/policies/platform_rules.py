"""Track how fresh the platform documentation rules are.

Platform rules (Power Pool eligibility, submission tests, theme quotas) change
over time. The local knowledge base documents carry a ``lastModified`` value, so
we snapshot the versions we last relied on and warn when a document changes or
the snapshot ages out. Live platform checks (the ``/check`` payload at submit)
remain the source of truth.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..config import Config
from ..utils.time import parse_iso, utc_now, utc_now_iso

DOC_FILES: dict[str, str] = {
    "power_pool": "007_Power_Pool_Alphas_documentation.json",
    "submission_tests": "003_Clear_these_tests_before_submitting_an_Alpha_documentation.json",
    "consultant_features": "007_Consultant_Features_documentation.json",
    "theme_calendar": "008_Theme_Calendar_documentation.json",
}


def _knowledge_dir(config: Config) -> Path:
    return Path(str(config.get("research.knowledge_dir") or ""))


def doc_versions(config: Config) -> dict[str, dict[str, Any]]:
    base = _knowledge_dir(config)
    versions: dict[str, dict[str, Any]] = {}
    for key, name in DOC_FILES.items():
        path = base / name
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        versions[key] = {
            "file": name,
            "title": str(data.get("title") or ""),
            "last_modified": str(data.get("lastModified") or ""),
        }
    return versions


def state_path(config: Config) -> Path:
    return config.data_dir / "platform_rules_state.json"


def state(config: Config) -> dict[str, Any]:
    path = state_path(config)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def refresh(config: Config, *, notes: str = "") -> dict[str, Any]:
    """Record that the current documents were reviewed and relied upon."""
    payload = {
        "checked_at": utc_now_iso(),
        "docs": doc_versions(config),
        "notes": notes[:300],
    }
    path = state_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def staleness(config: Config, max_age_days: float = 30.0) -> dict[str, Any]:
    current = doc_versions(config)
    prior = state(config)
    issues: list[str] = []
    checked = parse_iso(prior.get("checked_at"))
    if not prior:
        issues.append("no platform-rule snapshot; run `wq health rules --refresh`")
    elif checked is not None:
        age_days = (utc_now() - checked).days
        if age_days > max_age_days:
            issues.append(
                f"platform-rule snapshot is {age_days} days old "
                f"(limit {int(max_age_days)}); re-read the docs"
            )
    for key, doc in current.items():
        old = (prior.get("docs") or {}).get(key) or {}
        if (
            old.get("last_modified")
            and doc.get("last_modified")
            and doc["last_modified"] != old["last_modified"]
        ):
            issues.append(
                f"{key} document changed: {old['last_modified']} -> {doc['last_modified']}"
            )
    return {
        "stale": bool(issues),
        "issues": issues,
        "checked_at": prior.get("checked_at"),
        "docs": current,
    }
