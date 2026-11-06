"""Basic expression linting.

M1 deliberately keeps this small. Field/operator validation against the
platform catalogs will be added in a later milestone.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class LintResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


_FORBIDDEN = (
    "todo",
    "placeholder",
    "your_alpha",
    "your expression",
    "example_expression",
)


def lint_expression(expression: str) -> LintResult:
    errors: list[str] = []
    warnings: list[str] = []
    text = str(expression or "").strip()

    if not text:
        errors.append("Expression is empty")
        return LintResult(ok=False, errors=errors, warnings=warnings)

    if len(text) > 4000:
        errors.append("Expression is longer than 4000 characters")

    lowered = text.lower()
    for token in _FORBIDDEN:
        if token in lowered:
            errors.append(f"Expression contains placeholder token: {token}")

    if ";" in text:
        errors.append("Expression contains ';' which is not valid FASTEXPR")

    stack: list[str] = []
    pairs = {")": "(", "]": "["}
    for char in text:
        if char in "([":
            stack.append(char)
        elif char in ")]":
            if not stack or stack.pop() != pairs[char]:
                errors.append("Unbalanced parentheses/brackets")
                break
    if stack:
        errors.append("Unbalanced parentheses/brackets")

    if text.replace(".", "", 1).isdigit():
        warnings.append("Expression is a bare number")

    return LintResult(ok=not errors, errors=errors, warnings=warnings)


def ensure_valid(expression: str) -> None:
    result = lint_expression(expression)
    if not result.ok:
        raise ValueError("Invalid expression: " + "; ".join(result.errors))
