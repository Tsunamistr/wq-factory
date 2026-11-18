"""SuperAlpha: combine submitted ACTIVE alphas into a new signal."""

from __future__ import annotations

import json
import time
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..logging import get_logger
from ..platform.client import PlatformClient
from ..utils.json import dumps
from ..utils.time import utc_now_iso

logger = get_logger("research.superalpha")


def sync_platform_alphas(config: Config, status: str = "ACTIVE") -> int:
    """Pull the account's submitted alphas into the local component pool."""
    client = PlatformClient.from_config(config)
    client.ensure_authenticated()
    rows: list[dict[str, Any]] = []
    offset = 0
    limit = 50
    while True:
        response = None
        for attempt in range(5):
            response = client.request_once(
                "GET",
                client._url("/users/self/alphas"),
                params={"status": status, "limit": limit, "offset": offset},
                timeout=30,
            )
            if response.status_code == 429:
                retry_after = float(response.headers.get("Retry-After") or 5)
                logger.warning("Platform alpha list throttled; sleeping %.1fs", retry_after)
                time.sleep(max(retry_after, 3) * (attempt + 1))
                continue
            response.raise_for_status()
            break
        if response is None or response.status_code != 200:
            raise RuntimeError("Could not list platform alphas after retries")
        payload = response.json()
        batch = payload.get("results") or []
        rows.extend(batch)
        if not payload.get("next") or not batch:
            break
        offset += limit
        time.sleep(0.3)

    now = utc_now_iso()
    with transaction(config) as conn:
        for alpha in rows:
            settings = alpha.get("settings") or {}
            metrics = alpha.get("is") or {}
            expression = (alpha.get("regular") or {}).get("code")
            conn.execute(
                """
                INSERT INTO platform_alphas(
                    id, type, status, region, delay, universe, neutralization,
                    expression, tags_json, categories_json, sharpe, fitness,
                    turnover, returns, drawdown, margin, os_start_date,
                    submitted_at, raw_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    type = excluded.type,
                    status = excluded.status,
                    region = excluded.region,
                    delay = excluded.delay,
                    universe = excluded.universe,
                    neutralization = excluded.neutralization,
                    expression = excluded.expression,
                    tags_json = excluded.tags_json,
                    categories_json = excluded.categories_json,
                    sharpe = excluded.sharpe,
                    fitness = excluded.fitness,
                    turnover = excluded.turnover,
                    returns = excluded.returns,
                    drawdown = excluded.drawdown,
                    margin = excluded.margin,
                    os_start_date = excluded.os_start_date,
                    submitted_at = excluded.submitted_at,
                    raw_json = excluded.raw_json,
                    updated_at = excluded.updated_at
                """,
                (
                    alpha.get("id"),
                    alpha.get("type"),
                    alpha.get("status"),
                    settings.get("region"),
                    settings.get("delay"),
                    settings.get("universe"),
                    settings.get("neutralization"),
                    expression,
                    dumps(alpha.get("tags") or []),
                    dumps(alpha.get("classifications") or []),
                    metrics.get("sharpe"),
                    metrics.get("fitness"),
                    metrics.get("turnover"),
                    metrics.get("returns"),
                    metrics.get("drawdown"),
                    metrics.get("margin"),
                    (alpha.get("os") or {}).get("startDate"),
                    alpha.get("dateSubmitted"),
                    dumps(alpha),
                    now,
                ),
            )
    logger.info("Synced %s %s platform alphas", len(rows), status)
    return len(rows)


def list_components(
    config: Config,
    *,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    limit: int = 200,
) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT * FROM platform_alphas
            WHERE type = 'REGULAR' AND status = 'ACTIVE'
              AND region = ? AND delay = ? AND universe = ?
            ORDER BY sharpe DESC, fitness DESC
            LIMIT ?
            """,
            (region, delay, universe, limit),
        ).fetchall()
        return [row_to_dict(row) for row in rows]


def build_payload(
    selection: str,
    combo: str,
    *,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    neutralization: str = "SECTOR",
    decay: int = 6,
    truncation: float = 0.01,
    selection_limit: int = 20,
    component_activation: str = "IS",
    test_period: str = "P2Y",
) -> dict[str, Any]:
    return {
        "type": "SUPER",
        "settings": {
            "instrumentType": "EQUITY",
            "region": region,
            "universe": universe,
            "delay": delay,
            "decay": decay,
            "neutralization": neutralization,
            "truncation": truncation,
            "pasteurization": "ON",
            "unitHandling": "VERIFY",
            "nanHandling": "OFF",
            "selectionHandling": "POSITIVE",
            "selectionLimit": selection_limit,
            "maxTrade": "OFF",
            "maxPosition": "OFF",
            "language": "FASTEXPR",
            "visualization": False,
            "testPeriod": test_period,
            "componentActivation": component_activation,
            "simulationMode": "FULL",
        },
        "selection": selection,
        "combo": combo,
    }


def record_superalpha(config: Config, details: dict[str, Any]) -> str:
    metrics = details.get("is") or {}
    checks = metrics.get("checks") or []
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO superalphas(
                id, platform_alpha_id, selection, combo, settings_json, status,
                sharpe, fitness, turnover, returns, drawdown, margin,
                checks_json, raw_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status = excluded.status,
                sharpe = excluded.sharpe,
                fitness = excluded.fitness,
                turnover = excluded.turnover,
                returns = excluded.returns,
                drawdown = excluded.drawdown,
                margin = excluded.margin,
                checks_json = excluded.checks_json,
                raw_json = excluded.raw_json,
                updated_at = excluded.updated_at
            """,
            (
                details.get("id"),
                details.get("id"),
                (details.get("selection") or {}).get("code"),
                (details.get("combo") or {}).get("code"),
                dumps(details.get("settings") or {}),
                details.get("status"),
                metrics.get("sharpe"),
                metrics.get("fitness"),
                metrics.get("turnover"),
                metrics.get("returns"),
                metrics.get("drawdown"),
                metrics.get("margin"),
                dumps(checks),
                dumps(details),
                now,
                now,
            ),
        )
    return str(details.get("id"))


def simulate_superalpha(
    config: Config,
    payload: dict[str, Any],
    *,
    poll_seconds: int = 10,
    max_wait: int = 900,
) -> dict[str, Any] | None:
    client = PlatformClient.from_config(config)
    location = client.create_simulation(payload)
    logger.info("SuperAlpha simulation submitted: %s", location)
    deadline = time.time() + max_wait
    last: tuple[Any, Any] | None = None
    while time.time() < deadline:
        response = client.get_simulation(location)
        if response.status_code != 200:
            time.sleep(poll_seconds)
            continue
        data = response.json()
        state = (data.get("status"), data.get("progress"))
        if state != last:
            logger.info("SuperAlpha poll: status=%s progress=%s", *state)
            last = state
        if data.get("alpha") and data.get("status") not in ("PENDING", "RUNNING"):
            details = client.get_alpha(str(data["alpha"]))
            record_superalpha(config, details)
            return details
        if data.get("status") in ("ERROR", "FAIL"):
            logger.error("SuperAlpha simulation failed: %s", json.dumps(data)[:800])
            return None
        time.sleep(poll_seconds)
    logger.warning("SuperAlpha simulation timed out: %s", location)
    return None


def list_superalphas(config: Config, limit: int = 20) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT id, status, sharpe, fitness, turnover, selection, combo, created_at "
            "FROM superalphas ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [row_to_dict(row) for row in rows]
