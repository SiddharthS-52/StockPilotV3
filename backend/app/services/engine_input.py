"""Turn the repositories' state into the frames the engine reads (ledger -> `engine.analyze`)."""
from __future__ import annotations

from datetime import date

import pandas as pd

from ..domain.legacy_names import neutralize_frame  # noqa: F401  (documented bridge for migration code)
from .ports import Repositories

MOVEMENT_COLUMNS = ["movement_id", "date", "sku", "kind", "units", "unit_price", "unit_cost", "source", "note", "supplier_id"]
NAN = float("nan")


def _empty(columns) -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype=object) for c in columns})


def engine_store(repos: Repositories, *, opening_date: date, store_name: str, last_complete_sales_day: date) -> dict:
    ledger = repos.ledger
    reversed_ids = ledger.reversed_ids()
    live = [e for e in ledger.entries if e.reverses is None and e.entry_id not in reversed_ids]
    baseline = pd.DataFrame([{"sku": e.sku, "date": e.occurred_on.isoformat(), "closing_units": float(e.delta)}
                             for e in live if e.kind == "opening"], columns=["sku", "date", "closing_units"])
    rows = []
    for e in live:
        if e.kind == "opening":
            continue
        out_kind = e.kind in ("sale", "waste", "donation", "surplus_sale")
        rows.append({"movement_id": f"e{e.entry_id}", "date": e.occurred_on.isoformat(), "sku": e.sku, "kind": e.kind,
                     "units": float(abs(e.delta)) if out_kind else float(e.delta),
                     "unit_price": float(e.unit_price) if e.unit_price is not None else NAN,
                     "unit_cost": float(e.unit_cost) if e.unit_cost is not None else NAN,
                     "source": e.source_type, "note": e.note, "supplier_id": None})
    movements = pd.DataFrame(rows, columns=MOVEMENT_COLUMNS)
    links = pd.DataFrame([{"movement_id": f"e{entry_id}", "lot_id": lot_id, "units": float(units)}
                          for entry_id, lot_id, units in ledger.lot_links()], columns=["movement_id", "lot_id", "units"])
    counts = pd.DataFrame([{"count_id": f"COUNT-{i + 1}", "date": c.counted_on.isoformat(), "sku": c.sku,
                            "expected_units": float(c.expected), "counted_units": float(c.counted),
                            "adjustment_units": float(c.counted - c.expected), "note": ""}
                           for i, c in enumerate(ledger.counts)],
                          columns=["count_id", "date", "sku", "expected_units", "counted_units", "adjustment_units", "note"])
    orders, order_lines = repos.orders.frames()
    invoices, invoice_lines = repos.invoices.frames()
    lots = repos.lots.to_frame()
    return {
        "products": repos.catalog.products_frame(repos.costs.current_values(), repos.prices.current_values()),
        "suppliers": repos.catalog.suppliers_frame(), "supplier_items": repos.catalog.supplier_items_frame(),
        "policies": repos.catalog.policies_frame(), "baseline": baseline,
        "inventory_history": _empty(["date", "sku", "opening_stock_units", "closing_stock_units"]),
        "movements": movements, "movement_lots": links, "lots": lots,
        "invoices": invoices, "invoice_lines": invoice_lines, "orders": orders, "order_lines": order_lines,
        "staged_issues": repos.quarantine.to_frame(), "counts": counts,
        "markdowns": _empty(["markdown_id", "date", "sku", "lot_id", "old_price", "new_price", "qty_eligible", "status", "note"]),
        "price_changes": _empty(["change_id", "date", "sku", "old_price", "new_price", "old_cost", "note"]),
        "meta": {"baseline_date": opening_date.isoformat(), "store_name": store_name, "demo": "0",
                 "last_completed_sales_day": last_complete_sales_day.isoformat()},
    }
