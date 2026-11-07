"""Static checks and a local smoke test for BRAIN Python alphas.

The platform only returns ``status=FAIL`` without a useful traceback, so the
factory validates as much as possible locally before spending a simulation.
The smoke test mocks ``brain.alphas.alpha`` and feeds synthetic 2-D arrays to
the generated function. It is not a numerical parity test; it catches syntax,
shape, dtype, mutation, NaN and store mistakes.
"""

from __future__ import annotations

import ast
import sys
import types
from typing import Any

import numpy as np

_ALLOWED_IMPORTS = {
    "brain.alphas",
    "numpy",
    "numpy.typing",
    "scipy",
    "scipy.stats",
    "math",
    "warnings",
    "typing",
}

_FORBIDDEN_MODULES = {
    "os",
    "sys",
    "subprocess",
    "socket",
    "requests",
    "urllib",
    "pathlib",
    "importlib",
    "builtins",
    "ctypes",
    "multiprocessing",
    "threading",
    "time",
    "random",
    "pickle",
    "shutil",
}


def _parse_store_node(node: ast.AST) -> list[dict[str, Any]]:
    """Parse store=[{...}] without evaluating extend=np.float32(np.nan)."""
    if not isinstance(node, ast.List):
        return []
    result: list[dict[str, Any]] = []
    for element in node.elts:
        if not isinstance(element, ast.Dict):
            continue
        item: dict[str, Any] = {}
        for key_node, value_node in zip(element.keys, element.values):
            if not isinstance(key_node, ast.Constant) or not isinstance(
                key_node.value, str
            ):
                continue
            key = key_node.value
            if key == "extend":
                continue
            if isinstance(value_node, ast.Constant):
                item[key] = value_node.value
        if item:
            result.append(item)
    return result


def _decorator_spec(node: ast.FunctionDef) -> dict[str, Any] | None:
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Name):
            if decorator.func.id == "alpha":
                spec: dict[str, Any] = {}
                for keyword in decorator.keywords:
                    if keyword.arg == "data":
                        try:
                            spec["data"] = ast.literal_eval(keyword.value)
                        except (ValueError, SyntaxError):
                            spec["data"] = []
                    elif keyword.arg == "store":
                        spec["store"] = _parse_store_node(keyword.value)
                return spec
        if isinstance(decorator, ast.Name) and decorator.id == "alpha":
            return {"data": [], "store": []}
    return None


def _find_alpha_function(tree: ast.Module) -> tuple[ast.FunctionDef | None, dict[str, Any] | None]:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            spec = _decorator_spec(node)
            if spec is not None:
                return node, spec
    return None, None


def extract_fields(code: str) -> list[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    _, spec = _find_alpha_function(tree)
    if not spec:
        return []
    return [str(item) for item in (spec.get("data") or [])]


def extract_store(code: str) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    _, spec = _find_alpha_function(tree)
    if not spec:
        return []
    return [item for item in (spec.get("store") or []) if isinstance(item, dict)]


def _numeric_windows(tree: ast.Module) -> list[int]:
    windows: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name.startswith("ts_") or name in {"rank", "zscore", "winsorize"}:
                for arg in node.args[1:]:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)):
                        windows.append(int(arg.value))
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
            lower = node.slice.lower
            upper = node.slice.upper
            for value in (lower, upper):
                if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub):
                    if isinstance(value.operand, ast.Constant) and isinstance(
                        value.operand.value, int
                    ):
                        windows.append(abs(int(value.operand.value)))
    return windows


def infer_lookback(code: str) -> int:
    """Best-effort lookback from explicit ts windows and negative slices."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return 0
    windows = _numeric_windows(tree)
    return max(windows) if windows else 0


def _check_imports(tree: ast.Module) -> list[str]:
    errors: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module = alias.name
                root = module.split(".")[0]
                if root in _FORBIDDEN_MODULES:
                    errors.append(f"forbidden import: {module}")
                elif module not in _ALLOWED_IMPORTS and root not in {
                    item.split(".")[0] for item in _ALLOWED_IMPORTS
                }:
                    errors.append(f"unsupported import: {module}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            root = module.split(".")[0]
            if root in _FORBIDDEN_MODULES:
                errors.append(f"forbidden import: {module}")
            elif module not in _ALLOWED_IMPORTS and root not in {
                item.split(".")[0] for item in _ALLOWED_IMPORTS
            }:
                errors.append(f"unsupported import: {module}")
            if module == "brain" and any(alias.name != "alphas" for alias in node.names):
                errors.append("only brain.alphas may be imported")
    return errors


class _Store:
    def __init__(self, spec: list[dict[str, Any]]):
        object.__setattr__(self, "_spec", spec)
        for item in spec:
            name = str(item.get("name") or "")
            if name:
                object.__setattr__(self, name, None)


class _Data:
    def __init__(self, fields: list[str], lookback: int, n_inst: int, seed: int = 0):
        rng = np.random.default_rng(seed)
        rows = max(1, int(lookback) + 1)
        for field in fields:
            values = rng.normal(size=(rows, n_inst)).astype(np.float32)
            mask = rng.random(size=(rows, n_inst)) < 0.12
            values[mask] = np.nan
            values.flags.writeable = False
            setattr(self, field, values)
        universe = np.ones((rows, n_inst), dtype=np.int32)
        universe.flags.writeable = False
        self.universe = universe


def _smoke_test(
    code: str,
    fields: list[str],
    store_spec: list[dict[str, Any]],
    lookback: int,
    n_inst: int = 24,
) -> list[str]:
    errors: list[str] = []

    brain = types.ModuleType("brain")
    alphas = types.ModuleType("brain.alphas")

    def alpha(**kwargs):
        def decorator(function):
            function.__alpha_spec__ = kwargs
            return function

        return decorator

    alphas.alpha = alpha
    brain.alphas = alphas
    old_brain = sys.modules.get("brain")
    old_alphas = sys.modules.get("brain.alphas")
    sys.modules["brain"] = brain
    sys.modules["brain.alphas"] = alphas
    namespace: dict[str, Any] = {"__name__": "wq_python_alpha_smoke"}
    try:
        exec(compile(code, "<python-alpha>", "exec"), namespace)  # noqa: S102
        functions = [
            value
            for value in namespace.values()
            if callable(value) and hasattr(value, "__alpha_spec__")
        ]
        if not functions:
            return ["no @alpha-decorated function found after execution"]
        function = functions[-1]
        store = _Store(store_spec)
        for step in range(2):
            data = _Data(fields, lookback, n_inst, seed=step)
            try:
                result = function(data, store)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"runtime error on call {step + 1}: {type(exc).__name__}: {exc}")
                break
            if not isinstance(result, np.ndarray):
                errors.append(f"return is {type(result).__name__}, expected numpy.ndarray")
                break
            if result.shape != (n_inst,):
                errors.append(f"return shape {result.shape}, expected ({n_inst},)")
                break
            if result.dtype != np.float32:
                errors.append(f"return dtype {result.dtype}, expected float32")
            if not np.all(np.isfinite(result)):
                errors.append("return contains NaN or Inf; fill with 0.0 before returning")
            # Check that the function did not mutate the read-only input.
            for field in fields:
                if getattr(data, field).flags.writeable:
                    errors.append(f"input field {field} was made writeable")
    finally:
        if old_brain is None:
            sys.modules.pop("brain", None)
        else:
            sys.modules["brain"] = old_brain
        if old_alphas is None:
            sys.modules.pop("brain.alphas", None)
        else:
            sys.modules["brain.alphas"] = old_alphas
    return errors


def validate_python_alpha(
    code: str,
    *,
    lookback: int | None = None,
    run_smoke: bool = True,
) -> dict[str, Any]:
    code = str(code or "").strip()
    errors: list[str] = []
    warnings: list[str] = []
    if not code:
        return {"ok": False, "errors": ["empty code"], "warnings": [], "fields": [], "store": []}
    if len(code) > 30000:
        errors.append("code is longer than 30000 characters")

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return {
            "ok": False,
            "errors": [f"syntax error: {exc}"],
            "warnings": [],
            "fields": [],
            "store": [],
        }

    function, spec = _find_alpha_function(tree)
    if function is None or spec is None:
        errors.append("missing @alpha(data=[...], store=[...]) decorated function")
        fields: list[str] = []
        store_spec: list[dict[str, Any]] = []
    else:
        args = [arg.arg for arg in function.args.args]
        if args[:2] != ["data", "store"]:
            errors.append(f"function signature must start with (data, store), got {args}")
        fields = [str(item) for item in (spec.get("data") or [])]
        store_spec = [item for item in (spec.get("store") or []) if isinstance(item, dict)]
        if not fields:
            errors.append("@alpha(data=[...]) has no fields")
        if any(field == "universe" for field in fields):
            errors.append("do not list 'universe' in @alpha(data=[...]); it is always available")
        for item in store_spec:
            if not item.get("name"):
                errors.append("store item is missing a name")
            if item.get("dims") not in {"i", "xi"}:
                errors.append(
                    f"store item {item.get('name')} has dims={item.get('dims')!r}, expected 'i' or 'xi'"
                )

    errors.extend(_check_imports(tree))

    # Check data.<field> accesses against the declared field list.
    accessed: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "data":
                accessed.add(node.attr)
    undeclared = sorted(accessed - set(fields) - {"universe"})
    if undeclared:
        errors.append(f"data fields used but not declared in @alpha(data=...): {undeclared}")

    suggested = infer_lookback(code)
    if lookback is not None and int(lookback) > 115:
        errors.append("lookback > 115 is not supported by Python alphas")
    if suggested > 115:
        warnings.append(
            f"inferred lookback {suggested} exceeds the Python limit (<=115); use store or shorten windows"
        )

    if run_smoke and not errors:
        errors.extend(_smoke_test(code, fields, store_spec, int(lookback or suggested or 0)))

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "fields": fields,
        "store": store_spec,
        "function": function.name if function else None,
        "suggested_lookback": suggested,
    }
