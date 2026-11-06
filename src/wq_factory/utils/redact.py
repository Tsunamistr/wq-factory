"""Redaction helpers for logs and reports."""

from __future__ import annotations

import re
from typing import Any

_PATTERNS = [
    re.compile(r"(?i)(password\"?\s*[:=]\s*\"?)([^\",}\s]+)"),
    re.compile(r"(?i)(token\"?\s*[:=]\s*\"?)([^\",}\s]+)"),
    re.compile(r"(?i)(authorization\"?\s*[:=]\s*\"?)([^\",}\s]+)"),
    re.compile(r"(?i)(cookie\"?\s*[:=]\s*\"?)([^\",}\s]+)"),
    re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._~+/=-]+)"),
]


def redact_text(value: str) -> str:
    text = value
    for pattern in _PATTERNS:
        text = pattern.sub(lambda match: match.group(1) + "***", text)
    return text


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if str(key).lower() in {"password", "token", "authorization", "cookie", "secret"}:
                redacted[key] = "***" if item else ""
            else:
                redacted[key] = redact(item)
        return redacted
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value
