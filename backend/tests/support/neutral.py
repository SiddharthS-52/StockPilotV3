"""Adapters between V2's CAD-named frames (the oracle) and the V3 engine's neutral names."""
from __future__ import annotations

import pandas as pd

from app.domain.legacy_names import LEGACY_TO_NEUTRAL, neutralize_store  # noqa: F401  (re-exported)

# Quantity columns that are exact decimals (float64) in the V3 engine; V2 returned int64.
QUANTITY_COLUMNS = {"current_units", "sold_14d", "received_14d", "pending_units", "excess_units",
                    "remaining_units", "estimated_at_risk_units", "recorded_units"}


def neutralize_report(report: dict) -> dict:
    """V2 engine output re-expressed the way the V3 engine reports it."""
    out = {}
    for key, value in report.items():
        if isinstance(value, pd.DataFrame):
            frame = value.rename(columns=LEGACY_TO_NEUTRAL)
            for column in QUANTITY_COLUMNS & set(frame.columns):
                if pd.api.types.is_integer_dtype(frame[column]):      # (empty object columns stay object, as in V3)
                    frame[column] = frame[column].astype("float64")
            out[key] = frame
        elif isinstance(value, dict):
            out[key] = {LEGACY_TO_NEUTRAL.get(k, k): v for k, v in value.items()}
        else:
            out[key] = value
    return out
