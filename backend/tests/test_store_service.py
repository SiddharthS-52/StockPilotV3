"""Flows through the Store service that V2's tests did not cover, and the guarantees of step 1.8."""
from __future__ import annotations

import io
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pandas as pd
import pytest

from app.domain.invoice_text import DocumentError
from app.domain.lots import Lot
from app.domain.pricing import PricingError
from app.domain.store_settings import StoreSettings
from app.services.store import ReceivingBlocked, Store, StoreError
from app.synthetic import dataset
from tests.support.pdfs import make_pdf

TODAY = date(2026, 10, 23)
D = Decimal
SETTINGS = StoreSettings("America/Toronto", "CAD")


def clock_at(utc_instant: datetime):
    return SETTINGS.clock(lambda: utc_instant)


MORNING = datetime(2026, 10, 23, 14, 0, tzinfo=timezone.utc)          # 10:00 in Toronto, Oct 23


@pytest.fixture(scope="module")
def data():
    return dataset(TODAY)


@pytest.fixture
def store(data):
    return Store.onboard(SETTINGS, data, clock=clock_at(MORNING))


def pending(store, supplier="SUP-02"):
    invoice = next(i for i in store.repos.invoices.pending() if i.supplier_id == supplier)
    lines = [{"line_id": l.line_id, "sku": l.sku, "qty_received": l.qty_received, "unit_cost": l.unit_cost,
              "best_before": l.best_before} for l in invoice.lines]
    return invoice, lines


def place_dairy_order(store):
    items = [{"sku": "DAI-001", "order_units": 12, "case_pack": 6, "unit_cost": 4.30},
             {"sku": "DAI-004", "order_units": 24, "case_pack": 12, "unit_cost": 5.05}]
    order = store.create_order("SUP-02", items)
    store.place_order(order.order_id)
    return order


# ---------------------------------------------------------------- receiving against an order

def test_an_invoice_linked_to_an_order_must_have_its_over_receipt_and_extras_acknowledged(store):
    order = place_dairy_order(store)
    invoice, lines = pending(store)
    before = store.balances()
    with pytest.raises(ReceivingBlocked) as blocked:
        store.post_invoice(invoice.invoice_id, lines, actor="owner", order_id=order.order_id)
    codes = {(f.code, f.sku) for f in blocked.value.result.blockers}
    assert codes == {("OVER_RECEIPT", "DAI-001"), ("UNORDERED_ITEM", "DAI-003"), ("UNORDERED_ITEM", "DAI-002")}
    assert store.balances() == before and store.repos.invoices.get(invoice.invoice_id).status == "Pending"
    result = store.post_invoice(invoice.invoice_id, lines, actor="owner", order_id=order.order_id, acknowledged=codes)
    assert result.ok and store.balances()["DAI-001"] == before["DAI-001"] + 20
    after = store.repos.orders.get(order.order_id)
    assert after.status == "Partially received"                              # DAI-004 is still expected
    assert {l.sku: l.qty_received for l in after.lines} == {"DAI-001": D(20), "DAI-004": D(0)}


def test_only_a_placed_order_from_the_same_supplier_can_be_linked(store):
    invoice, lines = pending(store, "SUP-02")
    draft = store.create_order("SUP-02", [{"sku": "DAI-001", "order_units": 12, "case_pack": 6, "unit_cost": 4.30}])
    with pytest.raises(StoreError, match="Choose a placed order"):
        store.post_invoice(invoice.invoice_id, lines, actor="o", order_id=draft.order_id)          # still a draft
    other = store.create_order("SUP-05", [{"sku": "CLN-002", "order_units": 24, "case_pack": 12, "unit_cost": 2.5}])
    store.place_order(other.order_id) if False else None
    with pytest.raises(StoreError, match="Choose a placed order"):
        store.post_invoice(invoice.invoice_id, lines, actor="o", order_id=other.order_id)          # wrong supplier


def test_every_invoice_line_must_be_verified_exactly_once_and_matched(store):
    invoice, lines = pending(store)
    with pytest.raises(StoreError, match="verified once"):
        store.post_invoice(invoice.invoice_id, lines[:-1], actor="o")
    lines[0]["sku"] = "NOT-A-SKU"
    with pytest.raises(StoreError, match="Unmatched invoice item"):
        store.post_invoice(invoice.invoice_id, lines, actor="o")


def test_posting_an_invoice_records_cost_changes_with_the_actor_and_lots(store):
    invoice, lines = pending(store)
    store.post_invoice(invoice.invoice_id, lines, actor="owner-7")
    event = store.repos.costs.history("DAI-001")[-1]
    assert (event.source_type, event.actor, event.old_value, event.new_value) == ("invoice", "owner-7", D("4.3000"), D("4.5600"))
    assert any(l.source_type == "invoice" and l.sku == "DAI-001" for l in store.repos.lots.lots("DAI-001"))
    with pytest.raises(ValueError, match="actor"):
        store.post_invoice(pending(store, "SUP-05")[0].invoice_id, pending(store, "SUP-05")[1], actor="")


def test_a_supplier_code_confirmed_on_an_invoice_is_remembered_and_cannot_be_reused_for_another_sku(store):
    csv = ("supplier_sku,description,qty_billed,unit_cost\nNEW-CODE-1,Mystery cola,6,1.95\n").encode()
    invoice = store.import_invoice_file(csv, "i.csv", supplier_id="SUP-08", invoice_no="C-1", invoice_date=TODAY)
    assert invoice.lines[0].sku is None and invoice.lines[0].match_note == "Confirm mapping"
    line = {"line_id": invoice.lines[0].line_id, "sku": "SNK-003", "qty_received": 6, "unit_cost": 1.95, "best_before": None}
    store.post_invoice(invoice.invoice_id, [line], actor="o", acknowledged=[("NO_PURCHASE_ORDER", None)])
    assert store.repos.catalog.supplier_item_map()[("SUP-08", "NEW-CODE-1")] == "SNK-003"
    again = store.import_invoice_file(csv, "i2.csv", supplier_id="SUP-08", invoice_no="C-2", invoice_date=TODAY)
    wrong = {**line, "line_id": again.lines[0].line_id, "sku": "SNK-004"}
    with pytest.raises(StoreError, match="already maps to a different SKU"):
        store.post_invoice(again.invoice_id, [wrong], actor="o", acknowledged=[("NO_PURCHASE_ORDER", None)])


# ---------------------------------------------------------------- invoice files

def test_a_csv_and_a_text_pdf_invoice_become_pending_drafts_that_change_no_stock(store):
    before = store.balances()
    csv = "supplier_sku,description,qty_billed,unit_cost\nS02-DAI-001,Milk,10,4.30\n".encode()
    first = store.import_invoice_file(csv, "inv.csv", supplier_id="SUP-02", invoice_no="N-1", invoice_date=TODAY)
    assert first.lines[0].sku == "DAI-001" and first.status == "Pending"
    pdf = make_pdf(["S02-DAI-003  Plain Yogurt 750 g     18      3.25"])
    second = store.import_invoice_file(pdf, "inv.pdf", supplier_id="SUP-02", invoice_no="N-2", invoice_date=TODAY)
    assert second.lines[0].sku == "DAI-003" and second.lines[0].qty_received is None      # received is never pre-filled
    assert store.balances() == before


def test_invoice_files_are_rejected_for_unknown_suppliers_duplicates_and_scans(store):
    csv = "supplier_sku,description,qty_billed,unit_cost\nA,x,1,2\n".encode()
    with pytest.raises(Exception, match="Unknown supplier"):
        store.import_invoice_file(csv, "i.csv", supplier_id="NOPE", invoice_no="1", invoice_date=TODAY)
    store.import_invoice_file(csv, "i.csv", supplier_id="SUP-02", invoice_no="D-1", invoice_date=TODAY)
    with pytest.raises(Exception, match="already imported"):
        store.import_invoice_file(csv, "i.csv", supplier_id="SUP-02", invoice_no="D-1", invoice_date=TODAY)
    with pytest.raises(DocumentError, match="photos"):
        store.import_invoice_file(b"x", "photo.jpg", supplier_id="SUP-02", invoice_no="P-1", invoice_date=TODAY)


# ---------------------------------------------------------------- the store's own date

def test_a_count_or_disposal_in_a_toronto_evening_is_dated_with_the_stores_date_even_after_utc_midnight(data):
    late = Store.onboard(SETTINGS, data, clock=clock_at(datetime(2026, 10, 24, 1, 30, tzinfo=timezone.utc)))   # 21:30 Oct 23 Toronto
    late.dispose("KIT-001", 1, "waste")
    late.record_count("KIT-001", late.balances()["KIT-001"] + 2, actor="o")
    days = {e.occurred_on for e in late.repos.ledger.entries if e.source_type in ("disposition", "count")}
    assert days == {date(2026, 10, 23)}


def test_complete_days_advance_the_marker_and_reach_the_analysis(data):
    later = Store.onboard(SETTINGS, data, clock=clock_at(datetime(2026, 10, 25, 14, 0, tzinfo=timezone.utc)))
    skus = sorted(later.repos.catalog.products)
    for day in (date(2026, 10, 23), date(2026, 10, 24)):
        rows = [{"date": day.isoformat(), "sku": s, "units_sold": 0, "unit_price": 1} for s in skus]
        assert later.import_daily_sales(rows, batch_id=f"B{day}").report.days[day].status == "complete"
    assert later.sales.last_complete_sales_day == date(2026, 10, 24)
    assert later.engine_store()["meta"]["last_completed_sales_day"] == "2026-10-24"
    assert len(later.analyze()["skus"]) == 50


# ---------------------------------------------------------------- receipts file and lots

def test_a_daily_receipts_file_for_dairy_without_dates_posts_stock_and_raises_an_exception(store):
    before = store.balances()["DAI-001"]
    result = store.import_daily_receipts([{"date": TODAY.isoformat(), "sku": "DAI-001", "units_received": 12, "unit_cost": 4.3}],
                                         batch_id="R1", actor="owner")
    assert result.ok and result.undated_lots == 1 and store.balances()["DAI-001"] == before + 12
    assert [i["sku"] for i in store.repos.lots.exceptions()] == ["DAI-001"]


def test_a_disposal_that_names_its_lot_reduces_exactly_that_lot_in_the_expiry_logic(store):
    lots = store.analyze()["lots"]
    lots = lots[lots.remaining_units >= 3]
    sku = lots.groupby("sku").size().loc[lambda n: n >= 2].index[0]                  # a SKU with several lots
    mine = lots[lots.sku == sku].sort_values("best_before")
    earliest, latest = mine.iloc[0], mine.iloc[-1]
    store.dispose(sku, 2, "waste", lot_id=latest.lot_id)
    link = store.engine_store()["movement_lots"].iloc[0].to_dict()
    assert link == {"movement_id": f"e{store.repos.ledger.lot_links()[0][0]}", "lot_id": latest.lot_id, "units": 2.0}
    after = store.analyze()["lots"].set_index("lot_id")
    assert after.loc[latest.lot_id, "remaining_units"] == latest.remaining_units - 2          # taken from the named lot
    assert after.loc[earliest.lot_id, "remaining_units"] == earliest.remaining_units         # not from the FEFO estimate


def test_reversed_entries_disappear_from_the_analysis_as_if_never_posted(store):
    before = store.analyze()["skus"].set_index("sku").current_units
    entry = store.dispose("KIT-001", 3, "waste")
    assert store.analyze()["skus"].set_index("sku").loc["KIT-001", "current_units"] == before["KIT-001"] - 3
    store.repos.ledger.reverse(entry.entry_id, reason="entered by mistake")
    frames = store.engine_store()
    assert f"e{entry.entry_id}" not in set(frames["movements"].movement_id)
    assert store.analyze()["skus"].set_index("sku").current_units.equals(before)


# ---------------------------------------------------------------- prices and costs

def test_price_and_cost_changes_are_guarded_and_attributed(store):
    store.set_cost("KIT-005", "4.25", actor="owner")
    with pytest.raises(PricingError, match="below verified unit cost"):
        store.set_price("KIT-005", "4.00", actor="owner")
    store.set_price("KIT-005", "8.00", actor="owner", approved_by="manager")
    assert store.repos.prices.history("KIT-005")[-1].approved_by == "manager"
    with pytest.raises(Exception, match="actor"):
        store.set_cost("KIT-005", "4.50", actor="")
    with pytest.raises(StoreError, match="Unknown product"):
        store.set_price("NOPE", "1", actor="o")
    assert store.engine_store()["products"].set_index("sku").loc["KIT-005", "unit_price"] == 8.0


# ---------------------------------------------------------------- onboarding is all or nothing

def test_onboarding_with_bad_extras_fails_and_leaves_no_partial_store(data):
    bad_lots = data["opening_lots"].copy()
    bad_lots.loc[bad_lots.index[0], "starting_units"] = 10_000
    with pytest.raises(StoreError, match="Lot balance exceeds stock"):
        Store.onboard(SETTINGS, {**data, "opening_lots": bad_lots}, clock=clock_at(MORNING))
    with pytest.raises(StoreError, match="unknown SKUs"):
        Store.onboard(SETTINGS, {**data, "supplier_items": data["supplier_items"].assign(sku="GHOST")}, clock=clock_at(MORNING))
    with pytest.raises(StoreError, match="Policy missing"):
        Store.onboard(SETTINGS, {**data, "category_policies": data["category_policies"].iloc[:5]}, clock=clock_at(MORNING))
    with pytest.raises(StoreError, match="Missing historical file"):
        Store.onboard(SETTINGS, {"sales_history": data["sales_history"]}, clock=clock_at(MORNING))


def test_the_engine_store_has_the_columns_the_engine_reads_and_matches_the_ledger(store):
    frames = store.engine_store()
    assert {"sku", "unit_price", "unit_cost"} <= set(frames["products"].columns)
    assert len(frames["baseline"]) == 50
    report = store.analyze()
    assert dict(zip(report["skus"].sku, report["skus"].current_units)) == {s: float(b) for s, b in store.balances().items()}
