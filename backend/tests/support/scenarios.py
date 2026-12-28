"""Builds realistic V2 store states (through V2's own store API) for equivalence tests."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .frames import replicate
from .legacy import legacy_logic, legacy_store, legacy_synth

TODAY = date(2026, 10, 23)


def fresh_store(path: Path, k: int = 1, *, data_edit=None) -> None:
    data = replicate(legacy_synth.dataset(TODAY), k)
    if data_edit:
        data = data_edit(data)
    legacy_store.import_store(data, path)


def _full_sales_file(path: Path, day: date, rng) -> pd.DataFrame:
    """A full-catalogue POS file for one day, including zero-sales rows."""
    balances = legacy_store.balances(path)
    products = legacy_store.load(path)["products"].set_index("sku")
    rows = []
    for sku, stock in balances.items():
        units = int(min(rng.poisson(2.5), max(0, stock // 3)))
        rows.append({"date": day.isoformat(), "sku": sku, "units_sold": units,
                     "unit_price_cad": float(products.loc[sku, "unit_price_cad"])})
    return pd.DataFrame(rows)


def add_sales_days(path: Path, days: int, seed: int) -> date:
    rng = np.random.default_rng(seed)
    last = TODAY
    for n in range(days):
        last = TODAY + timedelta(days=n)
        legacy_store.import_daily(sales=_full_sales_file(path, last, rng), path=path)
    return last


def worked_store(path: Path, *, k: int = 1, seed: int = 1, days: int = 3) -> date:
    """Several days of POS files plus invoices, orders, counts, disposals and edits.

    Returns the last day with data; analysis is run on that day or later.
    """
    rng = np.random.default_rng(seed)
    fresh_store(path, k)
    last = add_sales_days(path, days, seed)

    # The first pending invoice (dairy) arrives a day LATE with an early best-before, so its lot
    # sorts first for first-expiring-first-out but must not be used for earlier sales.
    late_day = (TODAY + timedelta(days=1)).isoformat()
    state = legacy_store.load(path)
    pending_ids = state["invoices"][state["invoices"].status == "Pending"].invoice_id
    late_id = pending_ids.iloc[0] if len(pending_ids) else None   # replicated stores have no invoices
    if late_id is not None:
        with legacy_store.connect(path) as c:
            c.execute("UPDATE invoices SET invoice_date=? WHERE invoice_id=?", (late_day, late_id))
            c.commit()

    state = legacy_store.load(path)
    for invoice in state["invoices"][state["invoices"].status == "Pending"].itertuples():
        lines = state["invoice_lines"][state["invoice_lines"].invoice_id == invoice.invoice_id].copy()
        if invoice.invoice_id == late_id:
            lines["best_before"] = late_day
        legacy_store.post_invoice(
            invoice.invoice_id, lines[["line_id", "sku", "qty_received", "unit_cost_cad", "best_before"]], path=path)

    state = legacy_store.load(path)
    report = legacy_logic.analyze(state, last, now_hour=9)
    for supplier_id, group in report["order_lines"].groupby("supplier_id"):
        try:
            oid = legacy_store.create_order(supplier_id, group.to_dict("records"),
                                            group.iloc[0].delivery_day or last.isoformat(), last.isoformat(), path=path)
            legacy_store.change_order_status(oid, "Placed", path=path)
        except legacy_store.StoreError:
            pass  # below supplier minimum: stays a draft, which is a state worth testing too

    balances = legacy_store.balances(path)
    some = sorted(balances)[:: max(1, len(balances) // 12)][:12]
    for sku in some:
        legacy_store.record_count(sku, max(0, balances[sku] + int(rng.integers(-3, 4))), last.isoformat(), path=path)

    state = legacy_store.load(path)
    for lot in state["lots"].head(6).itertuples():
        stock = legacy_store.balances(path)[lot.sku]
        if stock >= 2:
            legacy_store.dispose_stock(lot.sku, 1, "waste", last.isoformat(), path=path, lot_id=lot.lot_id)
    for sku in some[:3]:
        if legacy_store.balances(path)[sku] >= 2:
            legacy_store.dispose_stock(sku, 1, "donation", last.isoformat(), path=path)
    if len(state["lots"]):
        first = state["lots"].iloc[0]
        legacy_store.prepare_markdown(first.sku, first.lot_id, 0.1, 1, last.isoformat(), path=path)

    products = legacy_store.load(path)["products"]
    legacy_store.set_price(products.sku.iloc[0], float(products.unit_price_cad.iloc[0]) + 1, last.isoformat(), path=path)
    policy = legacy_store.load(path)["policies"].set_index("category").iloc[0]
    values = policy.to_dict()
    values["lead_days"] = 4
    legacy_store.set_policy(policy.name, values, path=path)
    return last


# ------------------------------------------------------------------ comparison

def assert_same_report(old: dict, new: dict) -> None:
    assert set(old) == set(new)
    for key in old:
        if isinstance(old[key], pd.DataFrame):
            try:
                pd.testing.assert_frame_equal(old[key], new[key], check_exact=True)
            except AssertionError as exc:
                raise AssertionError(f"report['{key}'] differs: {exc}") from None
        else:
            assert old[key] == new[key], f"report['{key}'] differs: {old[key]!r} != {new[key]!r}"
