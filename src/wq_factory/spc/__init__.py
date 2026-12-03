"""SPC (Systematic Prediction Challenge) support for the WQ factory."""

from .client import (
    FREQUENCIES,
    disable,
    isin_ok,
    leaderboard,
    list_submissions,
    model_families,
    my_rank,
    set_weight,
    submit,
    validate_sample_output,
    validate_submission,
    valid_model_ids,
)
from .prompts import (
    CURATED_INSTRUMENTS,
    REQUIRED_OUTPUT_SCHEMA,
    build_prompt,
    build_sample_output,
    instrument_hint,
)

__all__ = [
    "FREQUENCIES",
    "CURATED_INSTRUMENTS",
    "REQUIRED_OUTPUT_SCHEMA",
    "build_prompt",
    "build_sample_output",
    "instrument_hint",
    "disable",
    "isin_ok",
    "leaderboard",
    "list_submissions",
    "model_families",
    "my_rank",
    "set_weight",
    "submit",
    "validate_sample_output",
    "validate_submission",
    "valid_model_ids",
]
