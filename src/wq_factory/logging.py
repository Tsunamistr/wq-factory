"""Logging setup."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import Config
from .utils.redact import redact_text


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            record.msg = redact_text(message)
            record.args = ()
        except Exception:
            pass
        return True


def setup_logging(config: Config | None = None, level: str | None = None) -> logging.Logger:
    root_logger = logging.getLogger("wq")
    if getattr(root_logger, "_wq_configured", False):
        return root_logger

    log_level = (level or (config.get("app.log_level", "INFO") if config else "INFO")).upper()
    root_logger.setLevel(log_level)

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redact_filter = RedactFilter()

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    console.addFilter(redact_filter)
    root_logger.addHandler(console)

    if config is not None:
        config.log_dir.mkdir(parents=True, exist_ok=True)
        log_path: Path = config.log_dir / "wq.log"
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redact_filter)
        root_logger.addHandler(file_handler)

    root_logger.propagate = False
    root_logger._wq_configured = True  # type: ignore[attr-defined]
    return root_logger


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"wq.{name}")
