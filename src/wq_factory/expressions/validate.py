"""Validate field identifiers in expressions."""

from __future__ import annotations

import re

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_KEYWORDS = {"true", "false", "null", "nan", "inf"}
_PARAMETER_NAMES = {
    "std",
    "nan",
    "filter",
    "dense",
    "rate",
    "k",
    "h",
    "lag",
    "lookback",
    "constant",
    "driver",
    "mode",
    "method",
    "group",
    "ignore",
    "by",
    "ascending",
    "descending",
}

_COMMON_IDENTIFIERS = {
    "market",
    "sector",
    "industry",
    "subindustry",
    "country",
    "exchange",
    "currency",
    "continent",
    "region",
    "close",
    "open",
    "high",
    "low",
    "volume",
    "vwap",
    "returns",
    "cap",
}


def identifiers(expression: str) -> set[str]:
    return set(_IDENT.findall(expression or ""))


def validate_fields(
    expression: str,
    allowed_fields: set[str],
    allowed_operators: set[str],
) -> list[str]:
    unknown = []
    for token in sorted(identifiers(expression)):
        if (
            token in allowed_fields
            or token in allowed_operators
            or token in _COMMON_IDENTIFIERS
            or token in _PARAMETER_NAMES
            or token.lower() in _KEYWORDS
        ):
            continue
        unknown.append(token)
    return unknown
