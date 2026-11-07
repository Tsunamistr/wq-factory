"""Dynamic LLM concurrency controller.

The factory shares the OpenCode Go upstream cell with the coding session and
with itself. A fixed concurrency is either too conservative or triggers
prefill_cap_refused 429s. This controller increases the limit by one after a
long clean period and decreases it by one when 429s become frequent.
"""

from __future__ import annotations

import threading
import time

from ..config import Config
from ..llm.client import (
    current_concurrency_limit,
    initialize_concurrency,
    recent_429,
    set_concurrency_limit,
)
from ..logging import get_logger
from ..utils.json import dumps
from ..utils.time import utc_now_iso

logger = get_logger("agents.concurrency")


class ConcurrencyController:
    def __init__(self, config: Config):
        self.config = config
        self._stop = threading.Event()
        dynamic = config.get("agents.dynamic_concurrency") or {}
        self.enabled = bool(dynamic.get("enabled", True))
        self.minimum = max(1, int(dynamic.get("min", 1)))
        self.maximum = max(self.minimum, int(dynamic.get("max", 6)))
        self.interval = max(5.0, float(dynamic.get("interval_seconds", 60)))
        self.increase_after = max(60.0, float(dynamic.get("increase_after_seconds", 1800)))
        self.decrease_window = max(30.0, float(dynamic.get("decrease_window_seconds", 600)))
        self.decrease_threshold = max(1, int(dynamic.get("decrease_threshold", 5)))
        self.cooldown = max(30.0, float(dynamic.get("cooldown_seconds", 600)))
        self.initial = max(
            self.minimum,
            min(self.maximum, int(config.get("agents.max_concurrent_requests", 3))),
        )
        self.state_path = config.data_dir / "llm_concurrency.json"
        self.last_change_at = time.time()

    def stop(self) -> None:
        self._stop.set()

    def _write_state(self, limit: int, reason: str) -> None:
        payload = {
            "limit": limit,
            "min": self.minimum,
            "max": self.maximum,
            "429_short": recent_429(self.decrease_window),
            "429_long": recent_429(self.increase_after),
            "short_window_seconds": int(self.decrease_window),
            "long_window_seconds": int(self.increase_after),
            "reason": reason,
            "updated_at": utc_now_iso(),
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(dumps(payload), encoding="utf-8")
        except OSError:
            logger.debug("Could not write concurrency state", exc_info=True)

    def tick(self) -> None:
        if not self.enabled:
            return
        now = time.time()
        limit = current_concurrency_limit()
        recent_short = recent_429(self.decrease_window)
        recent_long = recent_429(self.increase_after)
        if now - self.last_change_at < self.cooldown:
            self._write_state(limit, "cooldown")
            return
        if recent_short >= self.decrease_threshold and limit > self.minimum:
            new_limit = set_concurrency_limit(limit - 1)
            self.last_change_at = now
            logger.warning(
                "LLM concurrency %s -> %s: %s 429s in %ss",
                limit,
                new_limit,
                recent_short,
                int(self.decrease_window),
            )
            self._write_state(new_limit, "decrease")
            return
        if (
            recent_long == 0
            and limit < self.maximum
            and now - self.last_change_at >= self.increase_after
        ):
            new_limit = set_concurrency_limit(limit + 1)
            self.last_change_at = now
            logger.info(
                "LLM concurrency %s -> %s: no 429 in %ss",
                limit,
                new_limit,
                int(self.increase_after),
            )
            self._write_state(new_limit, "increase")
            return
        self._write_state(limit, "steady")

    def run_forever(self) -> None:
        limit = initialize_concurrency(self.initial)
        self.last_change_at = time.time()
        logger.info(
            "Dynamic LLM concurrency started at %s (min=%s max=%s)",
            limit,
            self.minimum,
            self.maximum,
        )
        self._write_state(limit, "start")
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("Concurrency controller tick failed")
            self._stop.wait(self.interval)
        logger.info("Dynamic LLM concurrency stopped")
