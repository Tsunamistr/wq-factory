"""LLM-assisted SPC prompt design.

The designer agent returns one or more prompt candidates. We validate every
sample output locally before it can be submitted, because the platform rejects
bad ISINs and bad confidence ranges with a generic 400.
"""

from __future__ import annotations

import json
from typing import Any

from ..agents.runner import AgentRunner
from ..config import Config
from ..logging import get_logger
from .prompts import CURATED_INSTRUMENTS, REQUIRED_OUTPUT_SCHEMA, build_prompt, build_sample_output
from .client import validate_sample_output

logger = get_logger("spc.designer")


def _default_sample() -> list[dict[str, Any]]:
    rows = []
    for index, item in enumerate(CURATED_INSTRUMENTS[:5]):
        rows.append(
            {
                "company_name": item["company_name"],
                "ticker": item["ticker"],
                "isin": item["isin"],
                "mic": item["mic"],
                "confidence_score": round(0.8 - 0.3 * index, 2),
                "investment_horizon": 20,
                "return_prediction": round(0.03 - 0.01 * index, 3),
            }
        )
    return rows


def design_prompts(
    config: Config,
    *,
    count: int = 3,
    theme: str | None = None,
    universe_note: str | None = None,
    model_family: str | None = None,
    frequency: str = "daily",
    max_attempts: int = 2,
) -> dict[str, Any]:
    context = {
        "task": "Design SPC (Systematic Prediction Challenge) prompts.",
        "count": max(1, int(count)),
        "theme": theme,
        "universe_note": universe_note,
        "model_family": model_family,
        "frequency": frequency,
        "output_schema": REQUIRED_OUTPUT_SCHEMA,
        "sample_instruments": [
            {
                "ticker": row["ticker"],
                "isin": row["isin"],
                "mic": row["mic"],
                "company_name": row["company_name"],
            }
            for row in CURATED_INSTRUMENTS[:20]
        ],
        "rules": [
            "Each prompt must be self-contained, <=10000 chars, and demand web search.",
            "Return ONLY a JSON array in the final model output, no markdown.",
            "Use 2-3 precise factors, not a long checklist.",
            "Use the lowest temperature for reproducibility.",
            "Sample output must be a JSON array of objects with company_name, ticker, isin, mic, confidence_score, investment_horizon, return_prediction.",
            "ISIN must be real and checksum-valid; reuse the provided sample instruments if unsure.",
            "confidence_score in [-1, 1]; investment_horizon integer >= 1.",
        ],
    }
    runner = AgentRunner(config)
    candidates: list[dict[str, Any]] = []
    for attempt in range(1, max_attempts + 1):
        result = runner.run("wq-spc-designer", context)
        if not result:
            continue
        raw = result.get("prompts") or []
        if not isinstance(raw, list):
            continue
        for item in raw:
            if not isinstance(item, dict):
                continue
            prompt = str(item.get("prompt") or "").strip()
            if not prompt:
                continue
            sample = item.get("sample_output") or item.get("sampleOutput")
            if isinstance(sample, str):
                try:
                    sample = json.loads(sample)
                except ValueError:
                    sample = None
            if not isinstance(sample, list) or not sample:
                sample = _default_sample()
            errors = validate_sample_output(sample)
            if errors:
                context["previous_errors"] = errors
                continue
            candidates.append(
                {
                    "name": str(item.get("name") or f"SPC candidate {len(candidates) + 1}")[:200],
                    "prompt": prompt,
                    "sample_output": sample,
                    "sample_output_json": json.dumps(sample, ensure_ascii=False),
                    "model_family": str(item.get("model_family") or model_family or ""),
                    "frequency": str(item.get("update_frequency") or frequency),
                    "weight": float(item.get("weight") or 0.0),
                    "thesis": str(item.get("thesis") or ""),
                    "validation_errors": [],
                }
            )
            if len(candidates) >= count:
                break
        if len(candidates) >= count:
            break
    return {
        "ok": bool(candidates),
        "count": len(candidates),
        "prompts": candidates[: max(1, int(count))],
        "guidance": {
            "min_names": 20,
            "max_names": 50,
            "example_prompt": build_prompt(
                task="Rank global large caps by recent analyst-estimate revisions "
                "combined with a short-term price-confirmation filter.",
                universe=universe_note or "Global developed-market large caps.",
            ),
            "example_sample_output": build_sample_output(limit=3),
        },
    }
