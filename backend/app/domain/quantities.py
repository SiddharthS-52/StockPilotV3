"""Exact quantity arithmetic: quantities are integer thousandths internally (decision D3)."""
from __future__ import annotations

from decimal import Decimal

import numpy as np
import pandas as pd

MILLI = 1000


def to_milli(values, what: str = "quantity") -> np.ndarray:
    """Exact integer thousandths of a quantity column (ints, floats or Decimals)."""
    series = values if isinstance(values, pd.Series) else pd.Series(list(values), dtype=object)
    arr = pd.to_numeric(series, errors="raise").to_numpy(dtype="float64")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{what} contains a missing or non-finite value")
    scaled = arr * MILLI
    rounded = np.rint(scaled)
    if not np.all(np.abs(scaled - rounded) < 1e-6):
        raise ValueError(f"{what} has more than 3 decimal places")
    return rounded.astype("int64")


def format_quantity(value) -> str:
    """A quantity for display: 12 not 12.0, 7.25 not 7.250000000000001."""
    return format(Decimal(str(round(float(value), 3))).normalize(), "f")
