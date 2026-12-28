"""Validating a store's history before it becomes the opening balance (plan step 1.8; V2 `_prep_input`).

Three files describe the past: sales, goods received, daily stock. They are accepted only if the
stock history RECONCILES: every SKU has a snapshot on the same final day, no movement is dated
after it, and for every SKU and day `closing = opening + received - sold` and each day's opening
equals the previous closing (gaps are bridged with the movements on the missing days). A failed
import is rejected as a whole. The final day's closing stock becomes the opening balance.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import pandas as pd

from .quantities import MILLI, to_milli


class OnboardingError(ValueError):
    pass


@dataclass(frozen=True)
class HistoryPlan:
    opening_date: date
    opening: dict[str, Decimal]                               # SKU -> stock at the end of the final day
    sales: tuple[tuple[date, str, Decimal, Decimal], ...]     # (day, sku, units, weighted price) per SKU-day
    receipts: tuple[tuple[date, str, Decimal, Decimal | None], ...]
    products: pd.DataFrame


def _need(frame: pd.DataFrame, names, label: str) -> None:
    missing = [c for c in names if c not in frame.columns]
    if missing:
        raise OnboardingError(f"{label}: missing columns: {', '.join(missing)}")


def _day(value) -> date:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise OnboardingError(f"Invalid date: {value!r} (use YYYY-MM-DD)") from None


def _units(series: pd.Series, name: str) -> pd.Series:
    try:
        milli = to_milli(series, name)
    except ValueError as exc:
        raise OnboardingError(str(exc)) from None
    if (milli < 0).any():
        raise OnboardingError(f"{name} cannot be negative")
    return pd.Series(milli, index=series.index)


def _money(series: pd.Series, name: str, *, optional: bool) -> pd.Series:
    values = pd.to_numeric(series, errors="coerce")
    if values.isna().any() and not optional:
        raise OnboardingError(f"{name} is required and must be numeric.")
    if ((values <= 0) | ~values.map(lambda v: pd.isna(v) or abs(v) != float("inf"))).any():
        raise OnboardingError(f"{name} must be greater than zero.")
    return values


def validate_history(sales: pd.DataFrame, receipts: pd.DataFrame, inventory: pd.DataFrame,
                     products: pd.DataFrame | None = None) -> HistoryPlan:
    sales, receipts, inventory = sales.copy(), receipts.copy(), inventory.copy()
    _need(sales, ["date", "sku", "units_sold", "unit_price"], "Historical sales")
    _need(receipts, ["date", "sku", "units_received", "unit_cost"], "Historical receipts")
    _need(inventory, ["date", "sku", "opening_stock_units", "closing_stock_units"], "Inventory snapshots")
    if products is None:
        _need(sales, ["category", "item_name"], "Historical sales (if no product catalog provided)")
        products = sales[["sku", "item_name", "category"]].drop_duplicates("sku").copy()
        products["barcode"], products["unit"] = "", "each"
        products["unit_price"] = sales.groupby("sku").unit_price.last().reindex(products.sku).values
        products["unit_cost"] = products.sku.map(receipts.sort_values("date").groupby("sku").unit_cost.last())
        products["price_sensitive"], products["tax_class"] = 0, "Review GST/HST"
    else:
        products = products.copy()
    _need(products, ["sku", "item_name", "category", "unit_price"], "Product list")
    for column, default in {"barcode": "", "unit": "each", "unit_cost": None, "price_sensitive": 0,
                            "tax_class": "Review GST/HST"}.items():
        if column not in products:
            products[column] = default
    if products.sku.astype(str).duplicated().any():
        raise OnboardingError("Product list contains duplicate SKUs.")
    known = set(products.sku.astype(str))
    for frame, label in ((sales, "Sales"), (receipts, "Receipts"), (inventory, "Inventory")):
        frame["sku"] = frame.sku.astype(str)
        unknown = set(frame.sku) - known
        if unknown:
            raise OnboardingError(f"{label}: unknown SKU(s): {', '.join(sorted(unknown)[:4])}")
        frame["date"] = frame.date.map(_day)
    if not len(inventory) or not len(sales):
        raise OnboardingError("Historical sales and inventory cannot be empty.")
    sales["milli"] = _units(sales.units_sold, "units_sold")
    receipts["milli"] = _units(receipts.units_received, "units_received") if len(receipts) else pd.Series(dtype="int64")
    sales["price"] = _money(sales.unit_price, "unit_price", optional=False)
    if len(receipts):
        receipts["cost"] = _money(receipts.unit_cost, "unit_cost", optional=True)
    inventory["open"] = _units(inventory.opening_stock_units, "opening_stock_units")
    inventory["close"] = _units(inventory.closing_stock_units, "closing_stock_units")
    if inventory[["date", "sku"]].duplicated().any():
        raise OnboardingError("Inventory has duplicate date/SKU snapshots.")
    latest = inventory.groupby("sku").date.max()
    if set(latest.index) != known or latest.nunique() != 1:
        raise OnboardingError("Every product needs an inventory snapshot on the same final historical day.")
    last_day = latest.iloc[0]
    if sales.date.max() > last_day or (len(receipts) and receipts.date.max() > last_day):
        raise OnboardingError("Historical sales/receipts cannot occur after the final inventory snapshot.")

    sold = sales.groupby(["date", "sku"]).milli.sum().to_dict()
    got = receipts.groupby(["date", "sku"]).milli.sum().to_dict() if len(receipts) else {}
    for sku, part in inventory.sort_values("date").groupby("sku"):
        previous = None
        for row in part.itertuples():
            if previous is not None:
                elapsed = (row.date - previous.date).days
                if elapsed < 1:
                    raise OnboardingError(f"Overlapping snapshots for {sku}.")
                expected_open = previous.close
                for n in range(1, elapsed):                       # missing days are bridged by their movements
                    day = previous.date + timedelta(days=n)
                    expected_open += got.get((day, sku), 0) - sold.get((day, sku), 0)
                if expected_open != row.open:
                    raise OnboardingError(f"Inventory opening balance does not reconcile: {sku} on {row.date}.")
            if row.open + got.get((row.date, sku), 0) - sold.get((row.date, sku), 0) != row.close:
                raise OnboardingError(f"Inventory closing balance does not reconcile: {sku} on {row.date}.")
            previous = row

    opening = {sku: Decimal(int(v)) / MILLI for sku, v in
               inventory[inventory.date == last_day].set_index("sku").close.items()}
    daily_sales = tuple(
        (day, sku, Decimal(int(g.milli.sum())) / MILLI,
         (sum(Decimal(str(p)) * int(m) for p, m in zip(g.price, g.milli)) / int(g.milli.sum())).quantize(Decimal("0.0001"))
         if g.milli.sum() else Decimal(str(g.price.iloc[0])).quantize(Decimal("0.0001")))
        for (day, sku), g in sales.groupby(["date", "sku"]))
    daily_receipts = tuple(
        (day, sku, Decimal(int(g.milli.sum())) / MILLI,
         (sum(Decimal(str(c)) * int(m) for c, m in zip(g.cost, g.milli)) / int(g.milli.sum())).quantize(Decimal("0.0001"))
         if g.cost.notna().all() and g.milli.sum() else None)
        for (day, sku), g in (receipts.groupby(["date", "sku"]) if len(receipts) else []))
    return HistoryPlan(last_day, opening, daily_sales, daily_receipts, products)
