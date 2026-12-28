"""Builds engine input frames (the shape `store.load()` returns) without a database.

Used to benchmark the engine at catalogue sizes that are too slow to import through V2's
SQLite layer. `history_days` keeps only recent movements, which is all the engine reads.
"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd


def replicate(data: dict, k: int) -> dict:
    """Clone the 50-SKU synthetic store k times; each copy keeps its own reconciled history."""
    if k == 1:
        return data
    out = dict(data)
    for name in ["products", "supplier_items", "sales_history", "purchases_history",
                 "inventory_history", "opening_lots"]:
        parts = []
        for i in range(k):
            f = data[name].copy()
            f["sku"] = f["sku"] + f"-{i}"
            if name == "products":
                f["barcode"] = f["barcode"].astype(str) + f"{i:04d}"
            if name == "supplier_items":
                f["supplier_sku"] = f["supplier_sku"] + f"-{i}"
            for col in ("transaction_id", "receipt_id", "lot_id"):
                if col in f:
                    f[col] = f[col].astype(str) + f"-{i}"
            parts.append(f)
        out[name] = pd.concat(parts, ignore_index=True)
    out["data_quality_examples"] = pd.DataFrame(columns=data["data_quality_examples"].columns)
    out["invoice_lines_example"] = pd.DataFrame(columns=data["invoice_lines_example"].columns)
    return out


def _empty(columns):
    return pd.DataFrame({c: pd.Series(dtype=object) for c in columns})


def frames_from_dataset(data: dict, today: date, history_days: int | None = None) -> dict:
    """Return a store dict equivalent to loading the dataset into V2's SQLite store."""
    baseline = (today - timedelta(days=1)).isoformat()
    sales, receipts = data["sales_history"], data["purchases_history"]
    if history_days is not None:
        keep_from = (today - timedelta(days=history_days)).isoformat()
        sales = sales[sales.date >= keep_from]
        receipts = receipts[receipts.date >= keep_from]
    sale_moves = pd.DataFrame({
        "movement_id": "hist-sale:" + sales.transaction_id.astype(str),
        "date": sales.date, "sku": sales.sku, "kind": "sale", "units": sales.units_sold.astype(int),
        "unit_price_cad": sales.unit_price_cad.astype(float), "unit_cost_cad": np.nan,
        "source": "historical-pos", "note": "", "supplier_id": None})
    receipt_moves = pd.DataFrame({
        "movement_id": "hist-receipt:" + receipts.receipt_id.astype(str),
        "date": receipts.date, "sku": receipts.sku, "kind": "receipt", "units": receipts.units_received.astype(int),
        "unit_price_cad": np.nan, "unit_cost_cad": pd.to_numeric(receipts.unit_cost_cad, errors="coerce"),
        "source": "historical-receipt", "note": "", "supplier_id": receipts.supplier_id})
    movements = pd.concat([sale_moves, receipt_moves], ignore_index=True)

    inv = data["inventory_history"]
    last = inv[inv.date == baseline]
    baseline_df = pd.DataFrame({"sku": last.sku.values, "date": baseline,
                                "closing_units": last.closing_stock_units.astype(int).values})
    products = data["products"].copy()
    products["unit_cost_cad"] = pd.to_numeric(products.unit_cost_cad, errors="coerce")
    supplier_items = data["supplier_items"].copy()
    supplier_items["last_case_cost_cad"] = pd.to_numeric(supplier_items.last_case_cost_cad, errors="coerce")
    staged = data["data_quality_examples"].copy()
    for col in ("reported_qty", "unit_price_cad", "reported_onhand"):
        staged[col] = pd.to_numeric(staged[col], errors="coerce")
    staged["resolution"] = ""
    return {
        "products": products, "suppliers": data["suppliers"].copy(), "supplier_items": supplier_items,
        "policies": data["category_policies"].copy(), "baseline": baseline_df,
        "inventory_history": _empty(["date", "sku", "opening_stock_units", "closing_stock_units"]),
        "movements": movements, "movement_lots": _empty(["movement_id", "lot_id", "units"]),
        "lots": data["opening_lots"].copy() if len(data["opening_lots"]) else _empty(
            ["lot_id", "sku", "received_date", "best_before", "starting_units", "source_ref"]),
        "invoices": _empty(["invoice_id", "supplier_id", "invoice_no", "invoice_date", "source_name", "status", "order_id"]),
        "invoice_lines": _empty(["line_id", "invoice_id", "line_no", "supplier_sku", "description", "sku",
                                 "qty_billed", "qty_received", "unit_cost_cad", "best_before", "match_note"]),
        "orders": _empty(["order_id", "supplier_id", "created_date", "delivery_date", "status", "notes"]),
        "order_lines": _empty(["order_id", "sku", "qty_ordered", "qty_received", "unit_cost_cad", "case_pack"]),
        "staged_issues": staged,
        "counts": _empty(["count_id", "date", "sku", "expected_units", "counted_units", "adjustment_units", "note"]),
        "markdowns": _empty(["markdown_id", "date", "sku", "lot_id", "old_price_cad", "new_price_cad",
                             "qty_eligible", "status", "note"]),
        "price_changes": _empty(["change_id", "date", "sku", "old_price_cad", "new_price_cad", "old_cost_cad", "note"]),
        "meta": {"baseline_date": baseline, "store_name": "bench", "demo": "1",
                 "last_completed_sales_day": baseline},
    }
