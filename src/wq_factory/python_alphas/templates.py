"""Prompt templates and helper snippets for Python alpha generation."""

from __future__ import annotations

BASE_TEMPLATE = '''from brain.alphas import alpha
import numpy as np
import numpy.typing as npt

# Optional: from scipy import stats

def safe_float32(values):
    """Cast to float32 and turn integer sentinels into NaN."""
    arr = np.asarray(values)
    if np.issubdtype(arr.dtype, np.integer):
        sentinel = np.iinfo(arr.dtype).min
        arr = arr.astype(np.float32)
        arr[arr == sentinel] = np.nan
    else:
        arr = arr.astype(np.float32, copy=True)
    return arr

def cs_rank(values):
    """Cross-sectional fractional rank in [0, 1]."""
    values = safe_float32(values)
    result = np.zeros_like(values, dtype=np.float32)
    valid = np.isfinite(values)
    if not valid.any():
        return result
    valid_values = values[valid]
    order = np.argsort(valid_values, kind="mergesort")
    ranks = np.empty(len(valid_values), dtype=np.float32)
    ranks[order] = np.arange(len(valid_values), dtype=np.float32)
    if len(valid_values) > 1:
        ranks /= len(valid_values) - 1
    result[valid] = ranks
    return result

def cs_zscore(values):
    values = safe_float32(values)
    result = np.zeros_like(values, dtype=np.float32)
    valid = np.isfinite(values)
    if valid.sum() > 1:
        current = values[valid]
        std = np.std(current)
        if std > 0:
            result[valid] = (current - np.mean(current)) / std
    return result

def ts_mean(series, window):
    return np.nanmean(series[-window:], axis=0).astype(np.float32)

def ts_zscore(series, window):
    window_values = series[-window:]
    mean = np.nanmean(window_values, axis=0)
    std = np.nanstd(window_values, axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        result = (window_values[-1] - mean) / std
    return np.nan_to_num(result, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)

@alpha(
    data=["close"],  # replace with MATRIX fields
    store=[],
)
def my_alpha(data, store) -> npt.NDArray[np.float32]:
    # data.<field> is [lookback + 1, n_instruments], today is [-1].
    # Return one float32 value per instrument, with no NaN/Inf.
    signal = -np.asarray(data.close[-1], dtype=np.float32)
    signal = np.nan_to_num(signal, nan=0.0).astype(np.float32)
    signal = signal - np.mean(signal)
    return signal.astype(np.float32)
'''

RULES = """
BRAIN Python alpha rules:
- One self-contained module. Allowed imports: numpy, numpy.typing, scipy,
  scipy.stats, math, warnings, brain.alphas. No os/sys/requests/pathlib/etc.
- Decorate exactly one function with @alpha(data=[...], store=[...]).
- Signature: def name(data, store) -> npt.NDArray[np.float32].
- data.<field> is a read-only 2-D float32 array [lookback + 1, n_instruments].
  Today is data.<field>[-1]. Copy before mutating.
- data.universe is always available. Do not list "universe" in data=[...].
- Return a 1-D float32 array of shape (n_instruments,). Never return NaN/Inf:
  use np.nan_to_num(..., nan=0.0).astype(np.float32) and subtract the cross-
  sectional mean.
- Python alphas do not support VECTOR or GROUP data fields, GLB region, or
  multi-simulation. Only MATRIX fields are safe.
- unitHandling and nanHandling must be absent from settings, not OFF.
- lookback is required and must be <= 115. Use store for longer history.
- NaN comparisons: NaN > x must stay NaN, not become 0. Use a helper that
  propagates NaN when the source field can be missing.
- store items are typed dicts:
  store=[{"name": "buf", "dims": "xi", "extend": np.float32(np.nan)}]
  dims="i" is the instrument axis; dims="xi" is [time, instrument].
  extend must be a numpy scalar of the matching dtype.
- Avoid pandas. Avoid Python loops over instruments. Prefer numpy vectorization.
- Keep the code simple. A Python alpha is a separate runtime, not a lossless
  translation of Fast Expression.
"""
