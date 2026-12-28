"""Audit fix #2: receiving must reconcile ordered, billed and physically received quantities."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd
import pytest

from app.domain.ledger import Ledger
from app.domain.receiving import (ERROR, NEEDS_ACK, WARNING, Invoice, InvoiceLine, PoLine, PurchaseOrder,
                                  Tolerances, post_invoice, reconcile)
from tests.support.legacy import legacy_store
from tests.support.scenarios import TODAY as V2_TODAY, fresh_store

D = Decimal
DAY = date(2026, 10, 23)


def po(*lines, status="Placed", supplier="SUP-02"):
    return PurchaseOrder("PO-1", supplier, status, tuple(PoLine(s, D(o), D(r), D(c)) for s, o, r, c in lines))


def inv(*lines, supplier="SUP-02"):
    return Invoice("INV-1", supplier, "1042", DAY, tuple(
        InvoiceLine(f"L{i}", s, D(b), D(r), D(c)) for i, (s, b, r, c) in enumerate(lines, 1)))


def codes(report, severity=None):
    return {(f.code, f.sku) for f in report.findings if severity is None or f.severity == severity}


def ledger_with(*skus_and_stock):
    led = Ledger()
    for sku, qty in skus_and_stock:
        led.post_opening(sku, date(2026, 10, 22), qty)
    return led


# ---------------------------------------------------------------- the V2 gaps, proven

def _v2_scenario(tmp_path):
    db = tmp_path / "s.sqlite3"
    fresh_store(db)
    state = legacy_store.load(db)
    items = [{"sku": "DAI-001", "order_units": 12, "case_pack": 6, "unit_cost_cad": 4.30},
             {"sku": "DAI-004", "order_units": 24, "case_pack": 12, "unit_cost_cad": 5.05}]
    oid = legacy_store.create_order("SUP-02", items, V2_TODAY.isoformat(), V2_TODAY.isoformat(), path=db)
    legacy_store.change_order_status(oid, "Placed", path=db)
    state = legacy_store.load(db)
    invoice = state["invoices"][(state["invoices"].supplier_id == "SUP-02") & (state["invoices"].status == "Pending")].iloc[0]
    lines = state["invoice_lines"][state["invoice_lines"].invoice_id == invoice.invoice_id].copy()
    return db, oid, invoice, lines


def test_v2_accepts_an_over_receipt_and_silently_ignores_unlisted_lines(tmp_path):
    """Characterisation of V2: 20 received against 12 ordered, and two items that were never ordered."""
    db, oid, invoice, lines = _v2_scenario(tmp_path)
    before = legacy_store.balances(db)
    legacy_store.post_invoice(invoice.invoice_id, lines[["line_id", "sku", "qty_received", "unit_cost_cad", "best_before"]],
                              order_id=oid, path=db)
    after = legacy_store.load(db)
    order_line = after["order_lines"].set_index("sku").loc["DAI-001"]
    assert order_line.qty_received == 20 and order_line.qty_ordered == 12       # over-receipt accepted silently
    assert set(after["order_lines"].sku) == {"DAI-001", "DAI-004"}              # DAI-003 / DAI-002 never touched the order
    now = legacy_store.balances(db)
    assert now["DAI-003"] == before["DAI-003"] + 18 and now["DAI-002"] == before["DAI-002"] + 12   # yet stock increased


def test_new_reconciliation_flags_everything_v2_missed(tmp_path):
    db, oid, invoice, lines = _v2_scenario(tmp_path)
    state = legacy_store.load(db)
    order = state["order_lines"][state["order_lines"].order_id == oid]
    purchase_order = PurchaseOrder(oid, "SUP-02", "Placed", tuple(
        PoLine(r.sku, D(int(r.qty_ordered)), D(int(r.qty_received)), D(str(r.unit_cost_cad))) for r in order.itertuples()))
    invoice_obj = Invoice(invoice.invoice_id, "SUP-02", invoice.invoice_no, date.fromisoformat(invoice.invoice_date), tuple(
        InvoiceLine(r.line_id, r.sku, D(int(r.qty_billed)), D(int(r.qty_received)), D(str(r.unit_cost_cad)))
        for r in lines.itertuples()))
    report = reconcile(invoice_obj, purchase_order)
    assert ("OVER_RECEIPT", "DAI-001") in codes(report, NEEDS_ACK)
    assert {("UNORDERED_ITEM", "DAI-003"), ("UNORDERED_ITEM", "DAI-002")} <= codes(report, NEEDS_ACK)
    assert ("SHORT_SHIPMENT", "DAI-001") in codes(report, WARNING)           # billed 24, received 20
    assert ("PRICE_VARIANCE", "DAI-001") in codes(report, WARNING)           # 4.56 vs 4.30
    assert ("NOT_DELIVERED_YET", "DAI-004") in codes(report)
    assert not report.can_post() and report.status_after == "Partially received"
    short = next(f for f in report.findings if f.code == "SHORT_SHIPMENT")
    assert short.value == D("18.24")


# ---------------------------------------------------------------- over-receipt and unlisted lines

def test_over_receipt_blocks_until_acknowledged_and_nothing_posts_meanwhile():
    led = ledger_with(("A", 10))
    order, invoice = po(("A", 12, 0, "2.00")), inv(("A", 20, 20, "2.00"))
    result = post_invoice(led, invoice, order)
    assert not result.ok and [f.code for f in result.blockers] == ["OVER_RECEIPT"]
    assert led.balance("A") == D(10) and len(led.entries) == 1
    done = post_invoice(led, invoice, order, acknowledged=[("OVER_RECEIPT", "A")])
    assert done.ok and led.balance("A") == D(30)


def test_acknowledging_a_different_item_does_not_unblock():
    led = ledger_with(("A", 10), ("B", 10))
    result = post_invoice(led, inv(("A", 20, 20, "2.00")), po(("A", 12, 0, "2.00")), acknowledged=[("OVER_RECEIPT", "B")])
    assert not result.ok


def test_unlisted_item_is_flagged_not_ignored_and_can_be_received_when_acknowledged():
    led = ledger_with(("A", 10), ("X", 0))
    order, invoice = po(("A", 10, 0, "2.00")), inv(("A", 10, 10, "2.00"), ("X", 6, 6, "3.00"))
    report = reconcile(invoice, order)
    assert codes(report, NEEDS_ACK) == {("UNORDERED_ITEM", "X")}
    result = post_invoice(led, invoice, order, acknowledged=[("UNORDERED_ITEM", "X")])
    assert result.ok and led.balance("X") == D(6)
    assert {l.sku for l in result.po_after.lines} == {"A"}               # the order itself is not altered with extras


def test_unlisted_item_that_was_billed_but_not_received_is_a_warning():
    report = reconcile(inv(("A", 10, 10, "2.00"), ("X", 6, 0, "3.00")), po(("A", 10, 0, "2.00")))
    assert ("UNORDERED_ITEM_BILLED", "X") in codes(report, WARNING) and report.can_post()


def test_over_receipt_across_two_deliveries_uses_what_was_already_received():
    order = po(("A", 20, 15, "2.00"))                                   # 15 already received on an earlier invoice
    assert ("OVER_RECEIPT", "A") in codes(reconcile(inv(("A", 8, 8, "2.00")), order), NEEDS_ACK)
    assert reconcile(inv(("A", 5, 5, "2.00")), order).can_post()


def test_two_lines_for_the_same_sku_are_added_together():
    report = reconcile(inv(("A", 8, 8, "2.00"), ("A", 8, 8, "2.00")), po(("A", 12, 0, "2.00")))
    assert ("OVER_RECEIPT", "A") in codes(report, NEEDS_ACK) and ("DUPLICATE_LINES", "A") in codes(report)


def test_over_receipt_tolerance_is_configurable():
    order, invoice = po(("A", 100, 0, "2.00")), inv(("A", 104, 104, "2.00"))
    assert not reconcile(invoice, order).can_post()
    assert reconcile(invoice, order, Tolerances(over_receipt_pct=D("5"))).can_post()


# ---------------------------------------------------------------- short shipments, billed vs received

def test_short_shipment_is_recorded_with_its_value_and_does_not_block():
    led = ledger_with(("A", 0))
    result = post_invoice(led, inv(("A", 24, 20, "2.50")), po(("A", 24, 0, "2.50")))
    short = next(f for f in result.reconciliation.findings if f.code == "SHORT_SHIPMENT")
    assert result.ok and short.severity == WARNING and short.value == D("10.00")
    assert led.balance("A") == D(20)                                    # stock follows what arrived, not what was billed
    assert result.po_after.status == "Partially received"               # 4 still expected


def test_received_more_than_billed_is_a_warning():
    report = reconcile(inv(("A", 10, 12, "2.00")), po(("A", 20, 0, "2.00")))
    assert ("OVER_DELIVERED_VS_BILLED", "A") in codes(report, WARNING)


def test_exact_delivery_completes_the_order_cleanly():
    report = reconcile(inv(("A", 10, 10, "2.00"), ("B", 5, 5, "1.00")), po(("A", 10, 0, "2.00"), ("B", 5, 0, "1.00")))
    assert report.findings == () and report.status_after == "Received" and report.can_post()


def test_closing_short_ends_the_order():
    report = reconcile(inv(("A", 6, 6, "2.00")), po(("A", 10, 0, "2.00")), close_short=True)
    assert report.status_after == "Closed short" and report.outstanding_after == {"A": D(4)}


# ---------------------------------------------------------------- errors can never be acknowledged

@pytest.mark.parametrize("invoice,order,code", [
    (inv(("A", 1, 1, "2.00"), supplier="SUP-09"), po(("A", 1, 0, "2.00")), "SUPPLIER_MISMATCH"),
    (inv(("A", 1, 1, "2.00")), po(("A", 1, 0, "2.00"), status="Received"), "ORDER_NOT_OPEN"),
    (inv(("A", 1, 1, "2.00")), po(("A", 1, 0, "2.00"), status="Cancelled"), "ORDER_NOT_OPEN"),
    (inv((None, 1, 1, "2.00")), po(("A", 1, 0, "2.00")), "UNMATCHED_ITEM"),
    (inv(("A", 1, 1, "0")), po(("A", 1, 0, "2.00")), "BAD_COST"),
    (inv(("A", -1, 1, "2.00")), po(("A", 1, 0, "2.00")), "BAD_QUANTITY"),
])
def test_errors_block_even_when_everything_is_acknowledged(invoice, order, code):
    led = ledger_with(("A", 0))
    everything = [(f.code, f.sku) for f in reconcile(invoice, order).findings]
    assert not reconcile(invoice, order).can_post(everything)
    result = post_invoice(led, invoice, order, acknowledged=everything)
    assert not result.ok and code in {f.code for f in result.blockers} and len(led.entries) == 1


# ---------------------------------------------------------------- prices and invoices without an order

def test_price_changes_are_graded():
    order = po(("A", 10, 0, "2.00"))
    assert reconcile(inv(("A", 10, 10, "2.05")), order).findings == ()                      # +2.5%: ignored
    small = reconcile(inv(("A", 10, 10, "2.10")), order)                                    # +5%: warning
    assert codes(small, WARNING) == {("PRICE_VARIANCE", "A")} and small.can_post()
    big = reconcile(inv(("A", 10, 10, "2.40")), order)                                      # +20%: needs ack
    assert codes(big, NEEDS_ACK) == {("PRICE_VARIANCE", "A")} and not big.can_post()
    assert reconcile(inv(("A", 10, 10, "1.50")), order).can_post() is False                 # -25% also needs a look


def test_invoice_without_an_order_warns_and_checks_prices_against_known_costs():
    report = reconcile(inv(("A", 10, 10, "2.40")), None, known_costs={"A": D("2.00")})
    assert ("NO_PURCHASE_ORDER", None) in codes(report, WARNING)
    assert ("PRICE_VARIANCE", "A") in codes(report, NEEDS_ACK)
    assert report.status_after is None
    clean = reconcile(inv(("A", 10, 10, "2.00")), None, known_costs={"A": D("2.00")})
    assert clean.can_post() and codes(clean, WARNING) == {("NO_PURCHASE_ORDER", None)}


# ---------------------------------------------------------------- posting

def test_billed_quantity_never_changes_stock_and_entries_are_traceable():
    led = ledger_with(("A", 5))
    result = post_invoice(led, inv(("A", 10, 7, "2.00")), po(("A", 10, 0, "2.00")))
    assert led.balance("A") == D(12)
    receipt = [e for e in led.entries if e.source_type == "invoice"][0]
    assert (receipt.kind, receipt.delta, receipt.unit_cost, receipt.source_ref, receipt.batch_id) == (
        "receipt", D(7), D("2.0000"), "L1", "INV-1")
    assert result.entry_ids == (receipt.entry_id,)


def test_a_failure_while_posting_leaves_no_partial_receipt():
    led = ledger_with(("A", 5))                                         # B has no opening balance in the ledger
    result = post_invoice(led, inv(("A", 4, 4, "2.00"), ("B", 4, 4, "2.00")), po(("A", 4, 0, "2.00"), ("B", 4, 0, "2.00")))
    assert not result.ok and "no opening balance" in result.errors[0]
    assert led.balance("A") == D(5) and len(led.entries) == 1


def test_zero_received_lines_post_nothing_but_are_still_reconciled():
    led = ledger_with(("A", 5))
    result = post_invoice(led, inv(("A", 10, 0, "2.00")), po(("A", 10, 0, "2.00")))
    assert result.ok and result.entry_ids == () and ("SHORT_SHIPMENT", "A") in codes(result.reconciliation)


def test_post_many_is_atomic_in_the_ledger():
    led = ledger_with(("A", 5), ("B", 5))
    with pytest.raises(Exception):
        led.post_many([dict(sku="A", on=DAY, kind="receipt", units=3, source_type="invoice"),
                       dict(sku="B", on=DAY, kind="sale", units=50, source_type="manual")])   # B would go negative
    assert led.balance("A") == D(5)
    ok = led.post_many([dict(sku="A", on=DAY, kind="receipt", units=3, source_type="invoice"),
                        dict(sku="B", on=DAY, kind="receipt", units=2, source_type="invoice")])
    assert [e.entry_id for e in ok] == [2, 3] and led.balance("B") == D(7)         # ids stay unique and sequential
