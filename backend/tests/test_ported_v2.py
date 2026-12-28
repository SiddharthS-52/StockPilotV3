"""V2's 23 behaviour tests (tests/test_stockpilot_v2.py), ported onto the V3 Store service.

Each test keeps its V2 name and intent. Where V2 asserted a rule, the V3 modules must still
satisfy it, through the audited domain code instead of SQLite. Changes from V2 are noted inline.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pandas as pd
import pytest

from app.domain import documents, engine
from app.domain.invoice_text import read_invoice_file
from app.domain.ledger import LedgerError
from app.domain.markdowns import MarkdownLabel
from app.domain.purchase_orders import OrderError
from app.domain.store_settings import StoreSettings
from app.services.store import ReceivingBlocked, Store, StoreError
from app.synthetic import dataset

TODAY = date(2026, 10, 23)
D = Decimal
SETTINGS = StoreSettings("America/Toronto", "CAD")


def fixed_clock(day=TODAY):
    # 10:00 on `day` in Toronto
    return SETTINGS.clock(lambda: datetime(day.year, day.month, day.day, 14, 0, tzinfo=timezone.utc))


@pytest.fixture(scope="module")
def data():
    return dataset(TODAY)


@pytest.fixture
def store(data):
    return Store.onboard(SETTINGS, data, clock=fixed_clock(), name="Maple Corner Grocery (Demo)")


def evaluate(store):
    return store.analyze()


def balance(store, sku):
    return store.balances()[sku]


def sale_row(sku, units, price, day=TODAY):
    return {"date": day.isoformat(), "sku": sku, "units_sold": units, "unit_price": price}


# 1
def test_synthetic_data_is_consistent_and_has_50_skus(data):
    assert len(data["products"]) == 50
    assert data["products"].category.nunique() == 10
    assert len(data["inventory_history"]) == 50 * 180
    assert len(data["sales_history"]) > 9000
    assert len(data["purchases_history"]) < 9000
    inv = data["inventory_history"].set_index(["date", "sku"])
    sales = data["sales_history"].groupby(["date", "sku"]).units_sold.sum().reindex(inv.index, fill_value=0)
    receipt = data["purchases_history"].groupby(["date", "sku"]).units_received.sum().reindex(inv.index, fill_value=0)
    assert ((inv.opening_stock_units + receipt - sales) == inv.closing_stock_units).all()
    assert (inv.closing_stock_units >= 0).all()
    assert data["data_quality_examples"].issue_id.nunique() >= 20


# 2
def test_demo_retains_mixed_healthy_and_unhealthy_categories(store):
    r = evaluate(store)
    assert {"Mixed", "Healthy", "Overstock", "Understock"}.issubset(set(r["categories"].health))
    assert (r["categories"].health == "Healthy").sum() >= 2
    assert (r["categories"].health == "Mixed").sum() >= 1
    assert r["summary"]["categories_attention"] >= 4
    assert len(r["skus"]) == 50


# 3
def test_silent_items_and_short_count_list_are_actionable(store):
    r = evaluate(store)
    assert {"SNK-004", "DAI-004", "CLN-002"}.issubset(set(r["silent"].sku))
    assert len(r["counts"]) == 10
    assert len(set(r["counts"].sku)) == 10


# 4
def test_quality_ranks_top_20_with_real_sources(store):
    r = evaluate(store)
    assert r["quality"]["missing_cost_items"] == 2
    assert r["quality"]["duplicate_barcodes"] == 1
    assert r["quality"]["impossible_counts"] == 5
    assert len(r["issues"]) >= 20
    assert r["issues"].impact.is_monotonic_decreasing


# 5
def test_order_rounding_and_suppliers(store):
    orders = evaluate(store)["order_lines"]
    assert len(orders) > 2
    assert (orders.order_units % orders.case_pack == 0).all()
    assert (orders.order_units > 0).all()
    assert orders.order_day.str.len().gt(0).all()
    assert orders.delivery_day.str.len().gt(0).all()


# 6
def test_adjusting_category_lead_changes_purchase_decisions(store):
    before = evaluate(store)["skus"].set_index("sku").loc["NUT-001", "suggested_order_units"]
    values = asdict(store.repos.catalog.policies["Dry Fruits & Nuts"])
    values["lead_days"] = 10
    store.repos.catalog.set_policy("Dry Fruits & Nuts", values)
    after = evaluate(store)["skus"].set_index("sku").loc["NUT-001", "suggested_order_units"]
    assert after >= before


# 7  (V2: daily import replaces matching date+SKU rows; now by ledger revisions, nothing is overwritten)
def test_daily_import_is_idempotent_and_replaces_values(store):
    sku = "KIT-001"
    initial = balance(store, sku)
    assert store.import_daily_sales([sale_row(sku, 2, 12.99)], batch_id="B1").ok
    assert balance(store, sku) == initial - 2
    assert store.import_daily_sales([sale_row(sku, 2, 12.99)], batch_id="B2").ok
    assert balance(store, sku) == initial - 2
    assert store.import_daily_sales([sale_row(sku, 3, 12.99)], batch_id="B3").ok
    assert balance(store, sku) == initial - 3
    assert store.sales.last_complete_sales_day == TODAY - timedelta(days=1)
    assert any(e.source_type == "reversal" for e in store.repos.ledger.entries)         # V3: the old value is kept on record


# 8
def test_import_with_negative_stock_rolls_back(store):
    sku = "KIT-001"
    before = balance(store, sku)
    result = store.import_daily_sales([sale_row(sku, int(before) + 999, 13.99)], batch_id="B1")
    assert not result.ok and "negative stock" in result.errors[0]
    assert balance(store, sku) == before
    assert not [e for e in store.repos.ledger.entries if e.source_type == "daily_import" and e.sku == sku]


# 9
def test_unknown_sales_quarantined_not_posted_and_no_duplicate(store):
    raw = [sale_row("UNKNOWN-077", 2, 5.49)]
    old = store.balances()
    result = store.import_daily_sales(raw, batch_id="B1")
    assert result.ok and result.quarantined == 1
    assert old == store.balances()
    store.import_daily_sales(raw, batch_id="B2")
    issues = [i for i in store.repos.quarantine.items() if i.source_ref == "UNKNOWN-077"]
    assert len(issues) == 1 and issues[0].reported_qty == 2
    store.resolve_quarantine(issues[0].issue_id, "map", sku="KIT-001")
    assert store.balances()["KIT-001"] == old["KIT-001"] - 2


# 10
def test_invoice_pending_does_not_automatically_receive_stock(store):
    before = store.balances()
    assert len(store.repos.invoices.pending()) >= 3
    assert store.balances() == before


def pending_invoice(store, supplier="SUP-02"):
    invoice = next(i for i in store.repos.invoices.pending() if i.supplier_id == supplier)
    lines = [{"line_id": l.line_id, "sku": l.sku, "qty_received": l.qty_received, "unit_cost": l.unit_cost,
              "best_before": l.best_before} for l in invoice.lines]
    return invoice, lines


# 11
def test_invoice_posting_received_not_billed_and_idempotent(store):
    invoice, lines = pending_invoice(store)
    before = store.balances()
    store.post_invoice(invoice.invoice_id, lines, actor="owner")
    assert store.balances()["DAI-001"] == before["DAI-001"] + 20          # billed 24, received 20
    assert store.balances()["DAI-003"] == before["DAI-003"] + 18
    assert store.repos.invoices.get(invoice.invoice_id).status == "Posted"
    with pytest.raises(StoreError, match="already posted"):
        store.post_invoice(invoice.invoice_id, lines, actor="owner")
    assert store.balances()["DAI-001"] == before["DAI-001"] + 20


# 12
def test_invoice_requires_best_before_for_short_life(store):
    invoice, lines = pending_invoice(store)
    for line in lines:
        line["best_before"] = None
    before = store.balances()
    with pytest.raises(ReceivingBlocked, match="best-before"):
        store.post_invoice(invoice.invoice_id, lines, actor="owner")
    assert before == store.balances()


# 13
def test_invoice_daily_purchase_duplicate_guard(store):
    invoice, lines = pending_invoice(store)
    raw = [{"date": TODAY.isoformat(), "sku": "DAI-001", "units_received": 20, "unit_cost": 4.4}]
    assert store.import_daily_receipts(raw, batch_id="B1", actor="owner").ok
    before = store.balances()
    with pytest.raises(ReceivingBlocked, match="daily receipts file"):
        store.post_invoice(invoice.invoice_id, lines, actor="owner")
    assert before == store.balances()


# 14
def test_physical_count_changes_ledger_and_resolves_bad_count(store):
    issue = store.repos.quarantine.open_items("impossible_count")[0]
    expected = store.balances()[issue.sku]
    store.resolve_quarantine(issue.issue_id, "count", verified_count=expected + 3)
    assert store.balances()[issue.sku] == expected + 3
    assert store.repos.quarantine.get(issue.issue_id).status == "resolved"
    assert len(store.repos.ledger.counts) == 1


# 15
def test_quality_score_improves_after_correcting_cost_and_duplicate(store):
    initial = evaluate(store)["quality"]["score"]
    store.set_cost("KIT-005", "4.25", actor="owner")
    store.set_cost("CAN-005", "1.3", actor="owner")
    store.repos.catalog.set_barcode("KIT-003", "6300009999999")
    better = evaluate(store)["quality"]
    assert better["score"] > initial
    assert better["missing_cost_items"] == 0
    assert better["duplicate_barcodes"] == 0


# 16
def test_draft_order_has_no_stock_and_supplier_minimum_protected(store):
    lines = evaluate(store)["order_lines"]
    sid = "SUP-01"
    own = lines[lines.supplier_id == sid]
    assert len(own) > 0
    before = store.balances()
    order = store.create_order(sid, own.to_dict("records"), date.fromisoformat(own.iloc[0].delivery_day))
    assert before == store.balances()
    assert store.repos.orders.get(order.order_id).status == "Draft"
    with pytest.raises(OrderError, match="draft already exists"):
        store.create_order(sid, own.to_dict("records"), date.fromisoformat(own.iloc[0].delivery_day))
    subtotal = float((own.order_units * own.unit_cost).sum())
    minimum = float(store.repos.catalog.suppliers[sid].minimum_order)
    if subtotal >= minimum:
        store.place_order(order.order_id)
        assert store.repos.orders.get(order.order_id).status == "Placed"
    else:
        with pytest.raises(OrderError, match="minimum not met"):
            store.place_order(order.order_id)
    assert before == store.balances()


# 17
def test_manual_supplier_can_be_assigned_to_existing_sku(store):
    store.repos.catalog.assign_supplier_item("RIC-001", "SUP-09", "CASH-RIC-001", 12)
    active = [i for i in store.repos.catalog.supplier_items if i.sku == "RIC-001" and i.preferred == 1]
    assert len(active) == 1 and active[0].supplier_id == "SUP-09" and active[0].case_pack == 12


# 18
def test_markdown_label_does_not_change_inventory_or_regular_price(store):
    row = evaluate(store)["markdowns"].iloc[0]
    before = store.balances()
    price = store.repos.prices.current(row.sku)
    label = store.prepare_markdown(row.sku, row.lot_id, 0.15, 1)
    assert before == store.balances() and store.repos.prices.current(row.sku) == price
    assert label in store.repos.markdowns.labels


# 19
def test_waste_and_surplus_reduce_stock_only_on_confirmation(store):
    sku = "KIT-001"
    before = balance(store, sku)
    store.dispose(sku, 2, "waste")
    assert balance(store, sku) == before - 2
    store.dispose(sku, 1, "surplus_sale", unit_price=3)
    assert balance(store, sku) == before - 3
    with pytest.raises(LedgerError, match="negative stock"):
        store.dispose(sku, int(before) + 30, "donation")
    assert balance(store, sku) == before - 3


# 20  (V2: price_changes table; V3: price history events)
def test_owner_price_change_is_not_a_stock_movement(store):
    sku = "NUT-003"
    before = store.balances()
    store.set_price(sku, "11.49", actor="owner")
    assert store.balances() == before
    assert store.repos.prices.current(sku) == D("11.4900")
    assert [e.source_type for e in store.repos.prices.history(sku)] == ["opening", "manual"]


# 21
def test_calendar_respects_order_cutoffs_and_delivery_weekdays():
    s = {"order_weekdays": "0,3", "delivery_weekdays": "1,4", "order_cutoff": "15:30", "lead_days": 2}
    thursday = date(2026, 10, 22)
    today_order, deliver = engine.next_delivery(s, 2, thursday, now_hour=15, now_minute=15)
    assert today_order == thursday
    assert deliver.weekday() in (1, 4)
    next_order, _ = engine.next_delivery(s, 2, thursday, now_hour=15, now_minute=45)
    assert next_order > thursday


# 22  (V2 generated PDFs with reportlab and read them with PyMuPDF; V3 reads with pypdf)
def test_pdf_invoice_and_printable_label_exports(store, data):
    part = data["invoice_lines_example"].query("invoice_no == 'INV-FRESH-1042'")
    rows = [(r.supplier_sku, r.description, float(r.qty_billed), float(r.unit_cost)) for r in part.itertuples()]
    pdf = documents.sample_invoice_pdf(rows, supplier_name="Northern Dairy Supply", supplier_id="SUP-02",
                                       invoice_no="INV-FRESH-1042", invoice_date=TODAY.isoformat())
    assert pdf[:4] == b"%PDF"
    parsed = read_invoice_file(pdf, "i.pdf")
    assert len(parsed.lines) == len(part)
    assert [int(l.qty_billed) for l in parsed.lines] == part.qty_billed.tolist()
    label = documents.label_pdf([MarkdownLabel("M1", TODAY, "BAK-001", "LOT-A", D("3.99"), D("2.99"), D(1))],
                                store_name="Store", currency="CAD", item_names={"BAK-001": "Bread"})
    assert label[:4] == b"%PDF"
    lines = evaluate(store)["order_lines"]
    own = lines[lines.supplier_id == "SUP-01"]
    order = store.create_order("SUP-01", own.to_dict("records"), date.fromisoformat(own.iloc[0].delivery_day))
    assert store.purchase_order_pdf(order.order_id)[:4] == b"%PDF"


# 23
def test_v1_three_file_history_can_be_onboarded(data):
    cols = {"sales_history": ["date", "sku", "category", "item_name", "units_sold", "unit_price"],
            "purchases_history": ["date", "sku", "units_received", "unit_cost"],
            "inventory_history": ["date", "sku", "opening_stock_units", "closing_stock_units"]}
    history = {name: data[name][fields].copy() for name, fields in cols.items()}
    legacy = Store.onboard(SETTINGS, history, clock=fixed_clock(), name="Legacy V1 Store")
    assert len(legacy.balances()) == 50
    assert len(legacy.repos.catalog.products) == 50
    assert len(legacy.repos.catalog.supplier_items) == 0
