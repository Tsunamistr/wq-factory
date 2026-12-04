"""SPC (Systematic Prediction Challenge) platform client and validation.

Live API behaviour, verified 2026-12:

- ``POST /competitions/spc/submissions`` requires ``name``, ``prompt``,
  ``sampleOutput``, ``modelFamily``, ``weight``, ``updateFrequency``.
- ``modelFamily`` is the full model id (``gpt-4o``), the family name is
  rejected. Valid ids come from ``OPTIONS`` on the submissions endpoint.
- ``sampleOutput`` is a JSON **array** of objects with
  ``company_name/ticker/isin/mic/confidence_score/investment_horizon/
  return_prediction``. The legacy ``{"ISIN|MIC": score}`` dict is rejected.
- Only ``weight`` can be patched; prompt edits require a new submission.
- Deleting is not supported; set weight to 0 to disable.
- Leaderboard: ``GET /consultant/boards/spc?board=YYYYMM``.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..config import Config
from ..logging import get_logger
from ..platform.client import PlatformClient, PlatformError

logger = get_logger("spc.client")

MODELS_PATH = "/competitions/spc/submissions"
BOARD_PATH = "/consultant/boards/spc"

FREQUENCIES = ("daily", "weekly", "monthly", "quarterly")
STATUS_ACTIVE = "Active"

_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_MIC_RE = re.compile(r"^[A-Z]{4}$")


def _isin_checksum_ok(isin: str) -> bool:
    if not _ISIN_RE.match(isin or ""):
        return False
    digits = "".join(str(int(ch, 36)) for ch in isin[:11])
    total = 0
    for index, ch in enumerate(reversed(digits)):
        value = int(ch)
        if index % 2 == 0:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return (10 - total % 10) % 10 == int(isin[11])


def isin_ok(isin: str) -> bool:
    return _isin_checksum_ok(isin)


def model_families(config: Config) -> dict[str, list[dict[str, str]]]:
    """Return {family: [{value,label}]} from the live OPTIONS response."""
    client = PlatformClient.from_config(config)
    client.ensure_authenticated()
    response = client.auth.session.request(
        "OPTIONS", client._url(MODELS_PATH), timeout=client.timeout
    )
    if response.status_code != 200:
        raise PlatformError(
            f"OPTIONS {MODELS_PATH} returned {response.status_code}: {response.text[:200]}",
            status=response.status_code,
            body=response.text,
        )
    payload = (response.json() or {}).get("actions", {}).get("POST", {})
    field = payload.get("modelFamily") or {}
    result: dict[str, list[dict[str, str]]] = {}
    for family in field.get("choices") or []:
        name = str(family.get("value") or "")
        items = [
            {"value": str(item.get("value")), "label": str(item.get("label") or "")}
            for item in (family.get("items") or [])
        ]
        if name and items:
            result[name] = items
    return result


def valid_model_ids(config: Config) -> set[str]:
    return {
        item["value"]
        for items in model_families(config).values()
        for item in items
    }


def validate_sample_output(raw: str | list[dict[str, Any]]) -> list[str]:
    """Validate sampleOutput the same way the platform does."""
    errors: list[str] = []
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ["sampleOutput is not valid JSON"]
    if not isinstance(payload, list) or not payload:
        return ["sampleOutput must be a non-empty JSON array"]
    required = (
        "company_name",
        "ticker",
        "isin",
        "mic",
        "confidence_score",
        "investment_horizon",
        "return_prediction",
    )
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            errors.append(f"item {index} is not an object")
            continue
        missing = [key for key in required if key not in item]
        if missing:
            errors.append(f"item {index} missing {missing}")
            continue
        if not _isin_checksum_ok(str(item["isin"])):
            errors.append(f"item {index} has invalid ISIN {item['isin']!r}")
        if not _MIC_RE.match(str(item["mic"] or "")):
            errors.append(f"item {index} has invalid MIC {item['mic']!r}")
        try:
            score = float(item["confidence_score"])
        except (TypeError, ValueError):
            errors.append(f"item {index} confidence_score is not numeric")
            score = 0.0
        if not -1.0 <= score <= 1.0:
            errors.append(f"item {index} confidence_score {score} outside [-1, 1]")
        try:
            horizon = int(item["investment_horizon"])
        except (TypeError, ValueError):
            errors.append(f"item {index} investment_horizon is not an integer")
            horizon = 0
        if horizon < 1:
            errors.append(f"item {index} investment_horizon must be >= 1")
        try:
            expected_return = float(item["return_prediction"])
        except (TypeError, ValueError):
            errors.append(f"item {index} return_prediction is not numeric")
            expected_return = 0.0
        if expected_return < 0.0:
            errors.append(
                f"item {index} return_prediction must be >= 0.0 "
                "(direction comes from confidence_score)"
            )
    return errors


def validate_submission(
    config: Config,
    *,
    name: str,
    prompt: str,
    sample_output: str,
    model_family: str,
    weight: float,
    update_frequency: str,
) -> list[str]:
    errors: list[str] = []
    name = (name or "").strip()
    prompt = prompt or ""
    if not name:
        errors.append("name is required")
    if len(name) > 200:
        errors.append("name exceeds 200 characters")
    if not prompt.strip():
        errors.append("prompt is required")
    if len(prompt) > 10000:
        errors.append(f"prompt exceeds 10000 characters ({len(prompt)})")
    if not isinstance(weight, (int, float)) or not 0.0 <= float(weight) <= 1.0:
        errors.append("weight must be between 0 and 1")
    if update_frequency not in FREQUENCIES:
        errors.append(f"updateFrequency must be one of {list(FREQUENCIES)}")
    try:
        models = valid_model_ids(config)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not load SPC model list: %s", exc)
        models = set()
    if models and model_family not in models:
        errors.append(
            f"modelFamily {model_family!r} is not a valid model id; "
            "use the full id such as 'gpt-4o'"
        )
    errors.extend(validate_sample_output(sample_output))
    return errors


def list_submissions(config: Config, limit: int = 50) -> dict[str, Any]:
    client = PlatformClient.from_config(config)
    response = client.get(MODELS_PATH, params={"limit": max(1, int(limit)), "offset": 0})
    return response.json() or {}


def submit(
    config: Config,
    *,
    name: str,
    prompt: str,
    sample_output: str,
    model_family: str,
    weight: float = 0.0,
    update_frequency: str = "daily",
) -> dict[str, Any]:
    client = PlatformClient.from_config(config)
    client.ensure_authenticated()
    payload = {
        "name": name.strip(),
        "prompt": prompt,
        "sampleOutput": sample_output,
        "modelFamily": model_family,
        "weight": round(float(weight), 2),
        "updateFrequency": update_frequency,
    }
    response = client.auth.session.post(
        client._url(MODELS_PATH), json=payload, timeout=client.timeout
    )
    if response.status_code not in (200, 201):
        raise PlatformError(
            f"SPC submit failed ({response.status_code}): {response.text[:500]}",
            status=response.status_code,
            body=response.text,
            url=client._url(MODELS_PATH),
        )
    return response.json() or {}


def set_weight(config: Config, submission_id: str, weight: float) -> dict[str, Any]:
    client = PlatformClient.from_config(config)
    client.ensure_authenticated()
    if not 0.0 <= float(weight) <= 1.0:
        raise ValueError("weight must be between 0 and 1")
    response = client.auth.session.patch(
        client._url(f"{MODELS_PATH}/{submission_id}"),
        json={"weight": round(float(weight), 2)},
        timeout=client.timeout,
    )
    if response.status_code != 200:
        raise PlatformError(
            f"SPC weight update failed ({response.status_code}): {response.text[:300]}",
            status=response.status_code,
            body=response.text,
        )
    return response.json() or {}


def disable(config: Config, submission_id: str) -> dict[str, Any]:
    return set_weight(config, submission_id, 0.0)


def run_count(config: Config, submission_id: str) -> int:
    """How many daily evaluations the platform has recorded for a prompt.

    The child records are the only observable proof that a prompt actually
    ran. A prompt at weight 0 is never evaluated, so this stays 0 forever.
    """
    client = PlatformClient.from_config(config)
    response = client.get(f"{MODELS_PATH}/{submission_id}", params={"limit": 1})
    payload = response.json() or {}
    return int(payload.get("count") or 0)


def leaderboard(config: Config, board: str | None = None, limit: int = 100) -> dict[str, Any]:
    client = PlatformClient.from_config(config)
    params: dict[str, Any] = {"limit": max(1, min(100, int(limit)))}
    if board:
        params["board"] = board
    response = client.get(BOARD_PATH, params=params)
    return response.json() or {}


def my_rank(config: Config, board: str | None = None) -> dict[str, Any] | None:
    """Scan the leaderboard pages until the current account appears."""
    account = None
    try:
        profile = PlatformClient.from_config(config).get("/users/self").json() or {}
        account = profile.get("id")
    except PlatformError:
        account = None
    if not account:
        return None
    board_data = leaderboard(config, board=board, limit=100)
    offset = 0
    total = int(board_data.get("count") or 0)
    while offset < total:
        for row in board_data.get("results") or []:
            if str(row.get("user")) == str(account):
                return row
        offset += 100
        if offset >= total:
            break
        client = PlatformClient.from_config(config)
        params: dict[str, Any] = {"limit": 100, "offset": offset}
        if board:
            params["board"] = board
        board_data = client.get(BOARD_PATH, params=params).json() or {}
    return None
