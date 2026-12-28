"""PostgreSQL -> the frames the engine reads (plan step 2.6).

Produces exactly what `app.services.engine_input.engine_store` produces from the in-memory repositories,
so `engine.analyze` gives the same answers whichever storage the numbers come from. Read-only; runs inside a
tenant transaction, so row-level security still applies.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd

from ..domain.cost_history import CostBook, PriceBook, ValueEvent
from ..domain.sales_import import last_complete_sales_day
from .db import tenant_tx

NAN = float("nan")
OUT_KINDS = ("sale", "waste", "donation", "surplus_sale")


def _num(value) -> float:
    return NAN if value is None else float(value)


def _day(value) -> str | None:
    return None if value is None else value.isoformat()


def _events(conn, store_id, attribute) -> list[ValueEvent]:
    rows = conn.execute("SELECT * FROM value_events WHERE store_id = %s AND attribute = %s ORDER BY id", (store_id, attribute)).fetchall()
    return [ValueEvent(r["id"], r["id"], r["attribute"], r["sku"], r["effective_on"], r["old_value"], r["new_value"], r["source_type"],
                       r["source_ref"], r["ledger_entry_id"], r["actor_label"], r["note"], r["approved_by"], r["reverts_id"]) for r in rows]


def load_engine_store(conn, tenant_id, store_id, user_id=None) -> dict:
    with tenant_tx(conn, tenant_id, user_id):
        q = lambda sql, *p: conn.execute(sql, p).fetchall()
        store = conn.execute("SELECT name FROM stores WHERE id = %s", (store_id,)).fetchone()
        costs = CostBook.from_events(_events(conn, store_id, "unit_cost")).current_values()
        prices = PriceBook.from_events(_events(conn, store_id, "unit_price")).current_values()
        products = [{"sku": r["sku"], "item_name": r["item_name"], "category": r["category"], "barcode": r["barcode"], "unit": r["unit"],
                     "unit_price": float(prices.get(r["sku"], r["unit_price"])),
                     "unit_cost": _num(costs.get(r["sku"], r["unit_cost"])), "price_sensitive": r["price_sensitive"], "tax_class": r["tax_class"]}
                    for r in q("SELECT * FROM products WHERE store_id = %s ORDER BY sku", store_id)]
        suppliers = [{"supplier_id": r["supplier_id"], "supplier_name": r["supplier_name"], "supplier_type": r["supplier_type"],
                      "order_weekdays": r["order_weekdays"], "delivery_weekdays": r["delivery_weekdays"], "order_cutoff": r["order_cutoff"],
                      "minimum_order": float(r["minimum_order"]), "lead_days": r["lead_days"]}
                     for r in q("SELECT * FROM suppliers WHERE store_id = %s ORDER BY supplier_id", store_id)]
        items = [{"supplier_id": r["supplier_id"], "supplier_sku": r["supplier_sku"], "sku": r["sku"], "case_pack": r["case_pack"],
                  "last_case_cost": _num(r["last_case_cost"]), "preferred": r["preferred"]}
                 for r in q("SELECT * FROM supplier_items WHERE store_id = %s ORDER BY supplier_id, supplier_sku", store_id)]
        policies = [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in r.items() if k not in ("tenant_id", "store_id")}
                    for r in q("SELECT * FROM policies WHERE store_id = %s ORDER BY category", store_id)]
        for p in policies:
            p["track_dates"] = int(p["track_dates"])

        entries = q("SELECT e.*, (SELECT true FROM ledger_entries r WHERE r.store_id = e.store_id AND r.reverses_entry_id = e.id) AS is_reversed "
                    "FROM ledger_entries e WHERE e.store_id = %s ORDER BY e.id", store_id)
        live = [e for e in entries if e["reverses_entry_id"] is None and not e["is_reversed"]]
        baseline = [{"sku": e["sku"], "date": _day(e["occurred_on"]), "closing_units": float(e["quantity_delta"])} for e in live if e["kind"] == "opening"]
        movements = [{"movement_id": f"e{e['id']}", "date": _day(e["occurred_on"]), "sku": e["sku"], "kind": e["kind"],
                      "units": float(abs(e["quantity_delta"])) if e["kind"] in OUT_KINDS else float(e["quantity_delta"]),
                      "unit_price": _num(e["unit_price"]), "unit_cost": _num(e["unit_cost"]), "source": e["source_type"], "note": e["note"],
                      "supplier_id": None} for e in live if e["kind"] != "opening"]
        links = [{"movement_id": f"e{e['id']}", "lot_id": e["lot_id"], "units": float(abs(e["quantity_delta"]))} for e in live if e["lot_id"]]
        counts = [{"count_id": f"COUNT-{i + 1}", "date": _day(r["counted_on"]), "sku": r["sku"], "expected_units": float(r["expected"]),
                   "counted_units": float(r["counted"]), "adjustment_units": float(r["counted"] - r["expected"]), "note": ""}
                  for i, r in enumerate(q("SELECT * FROM counts WHERE store_id = %s ORDER BY id", store_id))]
        lots = [{"lot_id": r["lot_id"], "sku": r["sku"], "received_date": _day(r["received_on"]), "best_before": _day(r["best_before"]),
                 "starting_units": float(r["units"]), "source_ref": r["source_ref"] or ""}
                for r in q("SELECT * FROM inventory_lots WHERE store_id = %s AND status = 'active' AND best_before IS NOT NULL ORDER BY lot_id", store_id)]
        orders = [{"order_id": r["order_id"], "supplier_id": r["supplier_id"], "created_date": _day(r["created_on"]), "delivery_date": _day(r["delivery_on"]),
                   "status": r["status"], "notes": r["notes"]} for r in q("SELECT * FROM purchase_orders WHERE store_id = %s ORDER BY order_id", store_id)]
        order_lines = [{"order_id": r["order_id"], "sku": r["sku"], "qty_ordered": float(r["qty_ordered"]), "qty_received": float(r["qty_received"]),
                        "unit_cost": float(r["unit_cost"]), "case_pack": r["case_pack"]}
                       for r in q("SELECT * FROM purchase_order_lines WHERE store_id = %s ORDER BY order_id, sku", store_id)]
        invoices = [{"invoice_id": r["invoice_id"], "supplier_id": r["supplier_id"], "invoice_no": r["invoice_no"], "invoice_date": _day(r["invoice_date"]),
                     "source_name": r["source_name"], "status": r["status"], "order_id": r["order_id"]}
                    for r in q("SELECT * FROM invoices WHERE store_id = %s ORDER BY invoice_id", store_id)]
        invoice_lines = [{"line_id": r["line_id"], "invoice_id": r["invoice_id"], "line_no": r["line_no"], "supplier_sku": r["supplier_sku"],
                          "description": r["description"], "sku": r["sku"], "qty_billed": float(r["qty_billed"]), "qty_received": _num(r["qty_received"]),
                          "unit_cost": float(r["unit_cost"]), "best_before": _day(r["best_before"]), "match_note": r["match_note"]}
                         for r in q("SELECT * FROM invoice_lines WHERE store_id = %s ORDER BY invoice_id, line_no", store_id)]
        issues = [{"issue_id": r["issue_id"], "issue_type": r["issue_type"], "source_ref": r["source_ref"], "sku": r["sku"], "date": _day(r["day"]),
                   "description": r["description"], "reported_qty": _num(r["reported_qty"]), "unit_price": _num(r["unit_price"]),
                   "reported_onhand": _num(r["reported_onhand"]), "status": r["status"], "resolution": r["resolution"]}
                  for r in q("SELECT * FROM quarantine_items WHERE store_id = %s ORDER BY issue_id", store_id)]
        complete = [r["day"] for r in q("SELECT day FROM sales_complete_days WHERE store_id = %s", store_id)]

    opening = min((date.fromisoformat(b["date"]) for b in baseline), default=None)
    frame = lambda rows, cols: pd.DataFrame(rows, columns=cols)
    empty = lambda cols: pd.DataFrame({c: pd.Series(dtype=object) for c in cols})
    return {
        "products": frame(products, ["sku", "item_name", "category", "barcode", "unit", "unit_price", "unit_cost", "price_sensitive", "tax_class"]),
        "suppliers": frame(suppliers, ["supplier_id", "supplier_name", "supplier_type", "order_weekdays", "delivery_weekdays", "order_cutoff", "minimum_order", "lead_days"]),
        "supplier_items": frame(items, ["supplier_id", "supplier_sku", "sku", "case_pack", "last_case_cost", "preferred"]),
        "policies": frame(policies, ["category", "low_days", "target_days", "high_days", "lead_days", "target_margin", "track_dates", "silent_zero_days", "max_markdown_pct"]),
        "baseline": frame(baseline, ["sku", "date", "closing_units"]),
        "inventory_history": empty(["date", "sku", "opening_stock_units", "closing_stock_units"]),
        "movements": frame(movements, ["movement_id", "date", "sku", "kind", "units", "unit_price", "unit_cost", "source", "note", "supplier_id"]),
        "movement_lots": frame(links, ["movement_id", "lot_id", "units"]),
        "lots": frame(lots, ["lot_id", "sku", "received_date", "best_before", "starting_units", "source_ref"]),
        "invoices": frame(invoices, ["invoice_id", "supplier_id", "invoice_no", "invoice_date", "source_name", "status", "order_id"]),
        "invoice_lines": frame(invoice_lines, ["line_id", "invoice_id", "line_no", "supplier_sku", "description", "sku", "qty_billed", "qty_received",
                                               "unit_cost", "best_before", "match_note"]),
        "orders": frame(orders, ["order_id", "supplier_id", "created_date", "delivery_date", "status", "notes"]),
        "order_lines": frame(order_lines, ["order_id", "sku", "qty_ordered", "qty_received", "unit_cost", "case_pack"]),
        "staged_issues": frame(issues, ["issue_id", "issue_type", "source_ref", "sku", "date", "description", "reported_qty", "unit_price",
                                        "reported_onhand", "status", "resolution"]),
        "counts": frame(counts, ["count_id", "date", "sku", "expected_units", "counted_units", "adjustment_units", "note"]),
        "markdowns": empty(["markdown_id", "date", "sku", "lot_id", "old_price", "new_price", "qty_eligible", "status", "note"]),
        "price_changes": empty(["change_id", "date", "sku", "old_price", "new_price", "old_cost", "note"]),
        "meta": {"baseline_date": opening.isoformat() if opening else "", "store_name": store["name"], "demo": "0",
                 "last_completed_sales_day": last_complete_sales_day(opening, complete).isoformat() if opening else ""},
    }
