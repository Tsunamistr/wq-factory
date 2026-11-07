"""Configuration loading for WQ Alpha Factory."""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


def find_project_root(start: Path | None = None) -> Path:
    """Find the project root.

    Priority:
    1. WQ_FACTORY_HOME environment variable.
    2. The nearest parent containing pyproject.toml and config/default.yaml.
    3. The current working directory.
    """
    env_root = os.environ.get("WQ_FACTORY_HOME")
    if env_root:
        return Path(env_root).expanduser().resolve()

    current = (start or Path.cwd()).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / "pyproject.toml").exists() and (candidate / "config" / "default.yaml").exists():
            return candidate
    return current


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a mapping: {path}")
    return data


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override into base and return a new dict."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _env_overrides() -> dict[str, Any]:
    """Small set of environment overrides useful for tests and deployment."""
    overrides: dict[str, Any] = {}
    mapping = {
        "WQ_DB_PATH": (("app", "db_path"), str),
        "WQ_DATA_DIR": (("app", "data_dir"), str),
        "WQ_REPORTS_DIR": (("app", "reports_dir"), str),
        "WQ_LOG_LEVEL": (("app", "log_level"), str),
        "WQ_LOG_DIR": (("app", "log_dir"), str),
        "WQ_CREDENTIALS_PATH": (("credentials", "path"), str),
        "WQ_PLATFORM_BASE_URL": (("platform", "base_url"), str),
        "WQ_DAILY_BATCH_LIMIT": (("research", "daily_batch_limit"), int),
        "WQ_DAILY_SIMULATION_BUDGET": (("research", "daily_simulation_budget"), int),
        "WQ_BATCH_SIZE": (("simulation", "batch_size"), int),
        "WQ_BATCH_CONCURRENCY": (("simulation", "batch_concurrency"), int),
        "WQ_AGENTS_ENABLED": (("agents", "enabled"), lambda value: value.lower() in {"1", "true", "yes", "on"}),
        "WQ_LLM_CONCURRENCY": (("agents", "max_concurrent_requests"), int),
    }
    for env_name, ((section, key), cast) in mapping.items():
        value = os.environ.get(env_name)
        if value is not None:
            try:
                overrides.setdefault(section, {})[key] = cast(value)
            except (TypeError, ValueError):
                continue
    return overrides


def _resolve_path(root: Path, value: str | Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    return path.resolve()


@dataclass
class Config:
    root: Path
    data: dict[str, Any] = field(default_factory=dict)

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def db_path(self) -> Path:
        return _resolve_path(self.root, self.get("app.db_path", "data/wq_factory.sqlite3"))

    @property
    def data_dir(self) -> Path:
        return _resolve_path(self.root, self.get("app.data_dir", "data"))

    @property
    def reports_dir(self) -> Path:
        return _resolve_path(self.root, self.get("app.reports_dir", "reports"))

    @property
    def log_dir(self) -> Path:
        return _resolve_path(self.root, self.get("app.log_dir", "data/logs"))

    @property
    def credentials_path(self) -> Path:
        return Path(self.get("credentials.path", "~/.config/opencode/cnhkmcp/credentials.json")).expanduser()

    @property
    def base_url(self) -> str:
        return str(self.get("platform.base_url", "https://api.worldquantbrain.com")).rstrip("/")

    @property
    def simulation_defaults(self) -> dict[str, Any]:
        return dict(self.get("simulation.defaults", {}))

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.log_dir, self.reports_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)


def load_config(root: Path | None = None) -> Config:
    root = find_project_root(root)
    config_dir = root / "config"
    merged: dict[str, Any] = {}
    for name in ("default.yaml", "strategy.yaml", "regions.yaml", "local.yaml"):
        merged = deep_merge(merged, _read_yaml(config_dir / name))
    merged = deep_merge(merged, _env_overrides())
    return Config(root=root, data=merged)
