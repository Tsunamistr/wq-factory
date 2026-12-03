"""SPC worker: periodic design, submit and monitor of SPC prompts.

SPC is independent from the regular alpha pipeline: it has its own daily quota,
its own leaderboard and its own risk profile. This worker is deliberately
conservative:

- it never submits more than ``daily_max`` prompts per day;
- every prompt starts at weight 0 (the operator or a later review raises it);
- it records every submission in the local registry;
- it refreshes the monthly board and stores a snapshot.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any

from ..config import Config
from ..db.connection import connection
from ..logging import get_logger
from ..notifications import alert
from ..utils.json import dumps
from ..utils.time import local_now, utc_now_iso
from . import client as spc_client
from . import designer as spc_designer
from . import registry as spc_registry

logger = get_logger("spc.worker")


def _board_id(now: datetime | None = None) -> str:
    moment = now or local_now()
    return f"{moment.year:04d}{moment.month:02d}"


class SPCWorker:
    def __init__(self, config: Config):
        self.config = config
        self._stop = threading.Event()
        self.enabled = bool(config.get("spc.enabled", False))
        self.interval = int(config.get("spc.worker_interval_seconds", 3600))
        self.design_count = int(config.get("spc.design_count", 2))
        self.daily_max = int(config.get("spc.max_new_per_day", 2))
        self.model_family = str(
            config.get("spc.model_family", "us.anthropic.claude-sonnet-4-6")
        )
        self.frequency = str(config.get("spc.update_frequency", "daily"))
        self.initial_weight = float(config.get("spc.initial_weight", 0.0))
        self.monitor_board = bool(config.get("spc.monitor_board", True))
        self.last_board_refresh: str | None = None

    def stop(self) -> None:
        self._stop.set()

    def today_count(self) -> int:
        start_local = local_now().replace(hour=0, minute=0, second=0, microsecond=0)
        start_utc = start_local.astimezone(timezone.utc)
        with connection(self.config) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM spc_prompts WHERE created_at >= ?",
                (start_utc.isoformat(timespec="seconds"),),
            ).fetchone()
        return int(row["n"] or 0) if row else 0

    def refresh_board(self) -> dict[str, Any] | None:
        board = _board_id()
        if not self.monitor_board:
            return None
        if self.last_board_refresh == utc_now_iso()[:13]:
            return None
        try:
            payload = spc_client.leaderboard(self.config, board=board, limit=100)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SPC board refresh failed: %s", exc)
            return None
        spc_registry.record_board_snapshot(self.config, board, payload)
        self.last_board_refresh = utc_now_iso()[:13]
        return payload

    def run_once(self) -> dict[str, Any]:
        if not self.enabled:
            return {"skipped": "disabled"}
        if (self.config.data_dir / "PAUSED").exists():
            return {"skipped": "paused"}
        board = self.refresh_board()

        remaining = max(0, self.daily_max - self.today_count())
        if remaining <= 0:
            return {"skipped": "daily_limit", "today": self.today_count()}

        result = spc_designer.design_prompts(
            self.config,
            count=min(self.design_count, remaining),
            theme=str(self.config.get("spc.theme") or "") or None,
            universe_note=str(self.config.get("spc.universe_note") or "") or None,
            model_family=self.model_family,
            frequency=self.frequency,
            max_attempts=int(self.config.get("spc.design_max_attempts", 2)),
        )
        if not result.get("ok"):
            logger.info("SPC design produced no valid prompt")
            return {
                "designed": 0,
                "skipped": "design_failed",
                "board_count": (board or {}).get("count"),
            }

        submitted = []
        for item in result.get("prompts") or []:
            sample = item["sample_output_json"]
            model_family = item.get("model_family") or self.model_family
            errors = spc_client.validate_submission(
                self.config,
                name=item["name"],
                prompt=item["prompt"],
                sample_output=sample,
                model_family=model_family,
                weight=self.initial_weight,
                update_frequency=self.frequency,
            )
            if errors:
                logger.warning("SPC candidate rejected locally: %s", errors)
                continue
            try:
                response = spc_client.submit(
                    self.config,
                    name=item["name"],
                    prompt=item["prompt"],
                    sample_output=sample,
                    model_family=model_family,
                    weight=self.initial_weight,
                    update_frequency=self.frequency,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("SPC submit failed: %s", exc)
                alert(self.config, "WARNING", "spc_submit_failed", str(exc))
                continue
            record = spc_registry.register(
                self.config,
                platform_id=str(response.get("id")),
                name=item["name"],
                prompt=item["prompt"],
                sample_output=sample,
                model_family=model_family,
                frequency=self.frequency,
                weight=self.initial_weight,
                thesis=item.get("thesis"),
                source="worker",
            )
            submitted.append(
                {
                    "platform_id": response.get("id"),
                    "local_id": record.get("id"),
                    "name": item["name"],
                }
            )
        return {
            "designed": len(result.get("prompts") or []),
            "submitted": submitted,
            "today": self.today_count(),
            "board_count": (board or {}).get("count"),
        }

    def run_forever(self) -> None:
        logger.info("SPC worker started (enabled=%s)", self.enabled)
        if not self.enabled:
            return
        while not self._stop.is_set():
            started = time.time()
            try:
                result = self.run_once()
                logger.info("SPC worker result: %s", dumps(result))
            except Exception as exc:  # noqa: BLE001
                logger.exception("SPC worker failed")
                alert(self.config, "ERROR", "spc_worker_failed", str(exc))
            elapsed = time.time() - started
            self._stop.wait(max(60.0, self.interval - elapsed))
        logger.info("SPC worker stopped")
