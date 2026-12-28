"""V2's CAD-suffixed names and their neutral V3 names (decision D9).

The currency belongs to the tenant/store configuration (`StoreSettings.currency`), not to column
names. This module is the ONLY place in the backend where the old `*_cad` names may appear: it
lets V2-format files and V2 data be read during migration. tests/test_currency_and_quantities.py
fails if a `_cad` name shows up anywhere else under `app/`.
"""
from __future__ import annotations

from typing import Mapping

import pandas as pd

LEGACY_TO_NEUTRAL: dict[str, str] = {
    # inputs
    "unit_price_cad": "unit_price", "unit_cost_cad": "unit_cost", "new_price_cad": "new_price",
    "last_case_cost_cad": "last_case_cost", "minimum_order_cad": "minimum_order", "old_cost_cad": "old_cost",
    # engine outputs
    "suggested_order_cost_cad": "suggested_order_cost", "inventory_value_cad": "inventory_value",
    "excess_value_cad": "excess_value", "order_cost_cad": "order_cost", "old_price_cad": "old_price",
    "suggested_price_cad": "suggested_price", "current_price_cad": "current_price", "impact_cad": "impact",
    "purchase_cad": "purchase_value", "excess_cad": "excess_value",
    "purchase_budget_cad": "purchase_budget", "expiring_cost_cad": "expiring_cost",
    "margin_opportunity_cad": "margin_opportunity", "unidentified_sales_cad": "unidentified_sales",
}

# CSV headers: the neutral name is preferred, the V2 name is still accepted on import.
HEADER_ALIASES: dict[str, str] = {"unit_price": "unit_price_cad", "unit_cost": "unit_cost_cad",
                                   "minimum_order": "minimum_order_cad", "last_case_cost": "last_case_cost_cad"}


def pick(row: Mapping, neutral: str):
    """Value of a column by its neutral name, falling back to the V2 header."""
    if neutral in row and row[neutral] is not None and str(row[neutral]).strip() != "":
        return row[neutral]
    return row.get(HEADER_ALIASES.get(neutral, ""), row.get(neutral))


def neutralize_frame(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.rename(columns=LEGACY_TO_NEUTRAL)


def neutralize_store(store: Mapping) -> dict:
    """V2-shaped input frames with neutral column names (non-frame entries are kept as they are)."""
    return {k: neutralize_frame(v) if isinstance(v, pd.DataFrame) else v for k, v in store.items()}
