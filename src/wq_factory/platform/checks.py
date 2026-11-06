"""Parse and normalize platform check results."""

from __future__ import annotations

from typing import Any


CHECK_RESULTS = {"PASS", "WARNING", "FAIL", "ERROR", "PENDING"}
HARD_FAIL_RESULTS = {"FAIL", "ERROR"}


def _iter_checks(payload: dict[str, Any] | None):
    if not payload:
        return
    for stage in ("is", "os"):
        node = payload.get(stage) or {}
        for check in node.get("checks") or []:
            yield stage, check


def extract_checks(
    alpha_details: dict[str, Any] | None,
    platform_check: dict[str, Any] | None,
    *,
    region: str | None = None,
) -> list[dict[str, Any]]:
    """Combine alpha details checks and /check checks.

    The /check source wins for duplicate names because it is the closer-to-
    submission view. The original objects are preserved in extra.
    """
    collected: dict[str, dict[str, Any]] = {}

    def add(source: str, stage: str, check: dict[str, Any]) -> None:
        name = str(check.get("name") or "UNKNOWN")
        item = {
            "name": name,
            "result": str(check.get("result") or "PENDING").upper(),
            "limit": check.get("limit"),
            "value": check.get("value"),
            "region": region,
            "source": source,
            "stage": stage,
            "extra": check,
        }
        key = name
        previous = collected.get(key)
        if previous is None or source == "platform_check":
            collected[key] = item

    for stage, check in _iter_checks(alpha_details):
        add("alpha_details", stage, check)
    for stage, check in _iter_checks(platform_check):
        add("platform_check", stage, check)

    return list(collected.values())


def summarize(checks: list[dict[str, Any]]) -> dict[str, int]:
    summary = {"pass": 0, "warning": 0, "fail": 0, "error": 0, "pending": 0, "total": len(checks)}
    for check in checks:
        result = str(check.get("result") or "").upper()
        if result == "PASS":
            summary["pass"] += 1
        elif result == "WARNING":
            summary["warning"] += 1
        elif result == "FAIL":
            summary["fail"] += 1
        elif result == "ERROR":
            summary["error"] += 1
        else:
            summary["pending"] += 1
    return summary


def by_name(checks: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    for check in checks:
        if check.get("name") == name:
            return check
    return None


def hard_failures(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [check for check in checks if str(check.get("result")).upper() in HARD_FAIL_RESULTS]


def pending_checks(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [check for check in checks if str(check.get("result")).upper() == "PENDING"]
