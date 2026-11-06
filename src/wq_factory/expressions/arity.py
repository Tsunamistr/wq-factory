"""Operator arity validation.

The platform rejects expressions like ts_zscore(x) with:
  Invalid number of inputs: 1, should be exactly 2

This module parses the operator definitions returned by /operators and checks
call sites before a simulation is submitted.

It also handles a platform quirk: some operators (currently ``hump``) only
accept their optional parameter by name. ``hump(x, 0.02)`` is rejected with
"Invalid number of inputs: 2, should be exactly 1", while
``hump(x, hump=0.02)`` is valid.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_CALL = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_DEF = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\((.*?)\)", re.DOTALL)
_NAMED = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)")


@dataclass(frozen=True)
class OperatorSpec:
    name: str
    min_args: int
    max_args: int | None
    variadic: bool = False
    optional: tuple[str, ...] = field(default_factory=tuple)

    @property
    def named_only(self) -> bool:
        """True when optional parameters must be passed by name."""
        return bool(self.optional) and not self.variadic and self.optional[0] == self.name


def _split_args(text: str) -> list[str]:
    args: list[str] = []
    depth = 0
    current: list[str] = []
    quote: str | None = None
    for char in text:
        if quote is not None:
            current.append(char)
            if (quote == "\u201c" and char == "\u201d") or (quote != "\u201c" and char == quote):
                quote = None
            continue
        if char in {'"', "'", "\u201c", "\u201d"}:
            quote = char
            current.append(char)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            args.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    if "".join(current).strip():
        args.append("".join(current).strip())
    return args


def parse_definition(definition: str) -> OperatorSpec | None:
    text = (definition or "").strip()
    match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\(", text)
    if not match:
        return None
    name = match.group(1)
    open_index = match.end() - 1
    depth = 0
    close_index = -1
    for index in range(open_index, len(text)):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                close_index = index
                break
    if close_index == -1:
        return None
    params_text = text[open_index + 1 : close_index]
    params = _split_args(params_text) if params_text.strip() else []
    required = 0
    variadic = False
    optional: list[str] = []
    for param in params:
        if "..." in param:
            variadic = True
            continue
        if "=" not in param:
            required += 1
        else:
            optional.append(param.split("=", 1)[0].strip())
    max_args = None if variadic else len(params)
    return OperatorSpec(name=name, min_args=required, max_args=max_args, variadic=variadic, optional=tuple(optional))


def build_specs(operators: list[dict[str, Any]]) -> dict[str, OperatorSpec]:
    specs: dict[str, OperatorSpec] = {}
    for item in operators:
        definition = str(item.get("definition") or "")
        if definition.strip() == "in":
            specs["in"] = OperatorSpec("in", 2, 2)
            continue
        spec = parse_definition(definition)
        if spec is None:
            continue
        description = str(item.get("description") or "").lower()
        if "two or more" in description or "two or more inputs" in description:
            spec = OperatorSpec(spec.name, 2, None, True, spec.optional)
        specs[spec.name] = spec
    return specs


def _calls(expression: str) -> list[tuple[str, list[str]]]:
    calls: list[tuple[str, list[str]]] = []
    for match in _CALL.finditer(expression):
        name = match.group(1)
        start = match.end() - 1
        depth = 0
        end = -1
        for index in range(start, len(expression)):
            char = expression[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        if end == -1:
            continue
        args_text = expression[start + 1 : end]
        calls.append((name, _split_args(args_text)))
    return calls


def _positional(args: list[str]) -> list[int]:
    return [index for index, arg in enumerate(args) if not _NAMED.match(arg)]


# Some operators need at least one named parameter even though the definition
# shows a default. The platform rejects the call without it.
REQUIRED_ONE_OF: dict[str, tuple[str, ...]] = {
    "bucket": ("range", "buckets"),
}


def validate_arity(expression: str, specs: dict[str, OperatorSpec]) -> list[str]:
    errors: list[str] = []
    for name, args in _calls(expression):
        spec = specs.get(name)
        if spec is None:
            errors.append(f"unknown operator: {name}")
            continue
        positional = _positional(args)
        count = len(positional)
        if count < spec.min_args:
            errors.append(f"{name} expects at least {spec.min_args} inputs, got {count}")
        if spec.max_args is not None and len(args) > spec.max_args:
            errors.append(f"{name} expects at most {spec.max_args} inputs, got {len(args)}")
        if spec.named_only and count > spec.min_args:
            param = spec.optional[0]
            errors.append(
                f"{name} optional parameter '{param}' must be passed by name, "
                f"e.g. {name}(x, {param}=...)"
            )
        required_one_of = REQUIRED_ONE_OF.get(name)
        if required_one_of:
            named = {match.group(1) for arg in args if (match := _NAMED.match(arg))}
            if not named.intersection(required_one_of):
                errors.append(
                    f"{name} requires one of: {', '.join(required_one_of)} "
                    f"(e.g. {name}(rank(x), {required_one_of[0]}=\"...\"))"
                )
        for arg in args:
            match = _NAMED.match(arg)
            if not match:
                continue
            allowed = set(spec.optional) | set(REQUIRED_ONE_OF.get(name, ()))
            if match.group(1) not in allowed and not spec.variadic:
                errors.append(f"{name} has no parameter '{match.group(1)}'")
    return errors


def _normalize_at(expression: str, specs: dict[str, OperatorSpec]) -> str:
    result: list[str] = []
    index = 0
    length = len(expression)
    while index < length:
        char = expression[index]
        if char.isalpha() or char == "_":
            end_name = index
            while end_name < length and (expression[end_name].isalnum() or expression[end_name] == "_"):
                end_name += 1
            name = expression[index:end_name]
            cursor = end_name
            while cursor < length and expression[cursor].isspace():
                cursor += 1
            if cursor < length and expression[cursor] == "(":
                depth = 0
                close = -1
                for pos in range(cursor, length):
                    if expression[pos] == "(":
                        depth += 1
                    elif expression[pos] == ")":
                        depth -= 1
                        if depth == 0:
                            close = pos
                            break
                if close == -1:
                    result.append(expression[index:])
                    break
                args = [_normalize_at(arg, specs) for arg in _split_args(expression[cursor + 1 : close])]
                spec = specs.get(name)
                if spec and spec.named_only:
                    positional = _positional(args)
                    for arg_index in positional[spec.min_args :]:
                        args[arg_index] = f"{spec.optional[0]}={args[arg_index]}"
                result.append(name + "(" + ", ".join(args) + ")")
                index = close + 1
                continue
            result.append(name)
            index = end_name
            continue
        result.append(char)
        index += 1
    return "".join(result)


def normalize_named_params(expression: str, specs: dict[str, OperatorSpec]) -> str:
    """Rewrite positional optional args for named-only operators.

    ``hump(rank(close), 0.02)`` -> ``hump(rank(close), hump=0.02)``
    """
    if not specs:
        return expression
    targets = [spec.name for spec in specs.values() if spec.named_only]
    if not any(f"{name}(" in expression for name in targets):
        return expression
    return _normalize_at(expression, specs)


# Operators whose optional parameter must be named. Kept as a static fallback
# so candidate ingestion does not need a platform round-trip.
KNOWN_NAMED_ONLY: dict[str, OperatorSpec] = {
    "hump": OperatorSpec("hump", 1, 2, False, ("hump",)),
}


def normalize_known_named_params(expression: str) -> str:
    return normalize_named_params(expression, KNOWN_NAMED_ONLY)
