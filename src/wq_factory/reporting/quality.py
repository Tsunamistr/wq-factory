"""Basic report quality checks."""

from __future__ import annotations

from typing import Any

_SENSITIVE = ("password", "authorization", "bearer ", "cookie")


def validate_report(content: str, facts: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    if not content.strip():
        issues.append("report is empty")
    if len(content) > 200_000:
        issues.append("report is unusually large")
    lowered = content.lower()
    for token in _SENSITIVE:
        if token in lowered:
            issues.append(f"possible sensitive token in report: {token}")
    if not facts:
        issues.append("facts are empty")
    if "generated_at" not in facts:
        issues.append("facts missing generated_at")
    return issues
