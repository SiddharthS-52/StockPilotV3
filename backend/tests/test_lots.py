"""Audit fix #3: stock received on ANY path enters expiry tracking (or raises a visible exception)."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from app.domain import engine
from app.domain.ledger import Ledger, LedgerError
from app.domain.lots import LotBook, LotError, record_receipt, reverse_receipt
from app.domain.receipts_import import post_daily_receipts
from app.domain.receiving import Invoice, InvoiceLine, PoLine, PurchaseOrder, post_invoice
from tests.support.frames import frames_from_dataset
from app.domain.legacy_names import neutralize_store
from tests.support.legacy import legacy_store, legacy_synth
from tests.support.scenarios import TODAY as V2_TODAY, fresh_store

D = Decimal
OPEN = date(2026, 10, 22)
D1, D2 = OPEN + timedelta(days=1), OPEN + timedelta(days=2)
STORE_TODAY = date(2026, 10, 26)
CATALOG = {"MILK": True, "EGGS": True, "CANS": False}          # True = category tracks best-before dates
BB = date(2026, 10, 30)


def rec(day, sku, units, cost="4.00", best_before=None):
    row = {"date": day.isoformat(), "sku": sku, "units_received": units, "unit_cost": cost}
    if best_before is not None:
        row["best_before"] = best_before.isoformat()
    return row


@pytest.fixture
def world():
    led, lots = Ledger(), LotBook()
    for sku in CATALOG:
        led.post_opening(sku, OPEN, 10)
    return led, lots


def post(world, rows, batch="B1"):
    led, lots = world
    return post_daily_receipts(led, lots, rows, catalog=CATALOG, opening_date=OPEN, store_today=STORE_TODAY, batch_id=batch)


# ---------------------------------------------------------------- the V2 gap, proven

def test_v2_daily_csv_receipt_of_dairy_never_creates_a_lot(tmp_path):
    db = tmp_path / "s.sqlite3"
    fresh_store(db)
    lots_before = legacy_store.load(db)["lots"]
    frame = pd.DataFrame([{"date": V2_TODAY.isoformat(), "sku": "DAI-001", "units_received": 12, "unit_cost_cad": 4.3}])
    before = legacy_store.balances(db)["DAI-001"]
    legacy_store.import_daily(receipts=frame, path=db)
    assert legacy_store.balances(db)["DAI-001"] == before + 12            # the stock is there...
    assert len(legacy_store.load(db)["lots"]) == len(lots_before)       # ...but no lot, so expiry logic cannot see it


# ---------------------------------------------------------------- daily receipts file

def test_dated_daily_receipt_creates_a_dated_lot(world):
    led, lots = world
    result = post(world, [rec(D1, "MILK", 12, best_before=BB)])
    assert result.ok and result.lots_created == 1 and result.undated_lots == 0
    (lot,) = lots.lots("MILK")
    assert (lot.best_before, lot.units, lot.unit_cost, lot.received_on) == (BB, D(12), D("4.0000"), D1)
    assert led.balance("MILK") == D(22) and lot.receipt_entry_id is not None
    assert list(lots.to_frame().lot_id) == [lot.lot_id]


def test_receipt_without_a_date_posts_stock_and_raises_a_visible_exception(world):
    led, lots = world
    result = post(world, [rec(D1, "MILK", 12)])
    assert result.ok and result.undated_lots == 1
    assert led.balance("MILK") == D(22)                                   # the goods did arrive
    (lot,) = lots.undated()
    assert lots.to_frame().empty                                          # not usable for expiry maths yet
    (issue,) = lots.exceptions()
    assert issue["kind"] == "undated_lot" and issue["sku"] == "MILK" and issue["impact"] == 48.0


def test_a_category_that_does_not_track_dates_gets_no_lot(world):
    led, lots = world
    result = post(world, [rec(D1, "CANS", 24, best_before=BB)])
    assert result.ok and lots.lots() == [] and any("ignored" in w for w in result.warnings)
    assert led.balance("CANS") == D(34)


def test_two_best_before_dates_in_one_day_make_two_lots_and_one_ledger_entry(world):
    led, lots = world
    post(world, [rec(D1, "MILK", 6, best_before=date(2026, 10, 28)), rec(D1, "MILK", 6, best_before=BB)])
    assert sorted((l.best_before, l.units) for l in lots.lots("MILK")) == [(date(2026, 10, 28), D(6)), (BB, D(6))]
    assert len([e for e in led.entries if e.source_type == "receipt_import"]) == 1


def test_reuploading_the_same_file_changes_nothing(world):
    led, lots = world
    rows = [rec(D1, "MILK", 12, best_before=BB)]
    post(world, rows)
    entries, events = led.entries, lots.events
    second = post(world, rows, batch="B2")
    assert second.ok and second.lots_created == 0
    assert led.entries == entries and lots.events == events


def test_a_corrected_file_supersedes_the_old_lot_and_keeps_it_as_history(world):
    led, lots = world
    post(world, [rec(D1, "MILK", 12, best_before=BB)])
    old = lots.lots("MILK")[0]
    post(world, [rec(D1, "MILK", 8, best_before=BB)], batch="B2")
    (new,) = lots.lots("MILK")
    assert new.units == D(8) and new.lot_id != old.lot_id
    assert lots.get(old.lot_id).status == "voided"
    assert led.balance("MILK") == D(18)
    assert sum(l.units for l in lots.lots("MILK")) == led.balance("MILK") - D(10)      # lots mirror received stock


def test_adding_the_date_in_a_re_upload_replaces_the_undated_lot_without_double_receiving(world):
    led, lots = world
    post(world, [rec(D1, "MILK", 12)])
    entries = len(led.entries)
    result = post(world, [rec(D1, "MILK", 12, best_before=BB)], batch="B2")
    assert result.ok and led.balance("MILK") == D(22) and len(led.entries) == entries
    assert lots.undated() == [] and lots.exceptions() == []
    assert [l.best_before for l in lots.lots("MILK")] == [BB]


def test_re_uploading_with_zero_units_voids_the_lot(world):
    led, lots = world
    post(world, [rec(D1, "MILK", 12, best_before=BB)])
    post(world, [rec(D1, "MILK", 0)], batch="B2")
    assert lots.lots("MILK") == [] and led.balance("MILK") == D(10)


def test_entering_the_missing_date_later_clears_the_exception(world):
    led, lots = world
    post(world, [rec(D1, "MILK", 12)])
    (lot,) = lots.undated()
    with pytest.raises(LotError, match="predates receipt"):
        lots.date_lot(lot.lot_id, D1 - timedelta(days=1))
    lots.date_lot(lot.lot_id, BB, by="owner")
    assert lots.exceptions() == [] and list(lots.to_frame().best_before) == [BB.isoformat()]
    assert any(e[1] == "dated" for e in lots.events)


@pytest.mark.parametrize("row,message", [
    (rec(D1, "MILK", 12, best_before=D1 - timedelta(days=1)), "predates receipt"),
    (rec(D1, "NOPE", 12), "not in the catalogue"),
    ({**rec(D1, "MILK", 12), "best_before": "30/10/2026"}, "best_before must be"),
    (rec(OPEN, "MILK", 12), "not after the opening"),
    (rec(STORE_TODAY + timedelta(days=1), "MILK", 12), "in the future"),
    (rec(D1, "MILK", -2), "zero or more"),
])
def test_bad_rows_reject_the_whole_file(world, row, message):
    led, lots = world
    before = led.entries
    result = post(world, [rec(D1, "EGGS", 3, best_before=BB), row])
    assert not result.ok and any(message in e for e in result.errors)
    assert led.entries == before and lots.lots() == []


def test_a_receipt_already_booked_from_an_invoice_cannot_be_booked_again_from_the_file(world):
    led, lots = world
    invoice = Invoice("I1", "SUP", "1", D1, (InvoiceLine("L1", "MILK", D(6), D(6), D(4), best_before=BB),))
    assert post_invoice(led, invoice, None, acknowledged=[("NO_PURCHASE_ORDER", None)], dated_skus={"MILK"}, lots=lots).ok
    result = post(world, [rec(D1, "MILK", 6, best_before=BB)])
    assert not result.ok and "already recorded from an invoice" in result.errors[0]
    assert led.balance("MILK") == D(16)


def test_an_invoice_for_stock_already_received_through_the_file_is_blocked(world):
    led, lots = world
    assert post(world, [rec(D1, "MILK", 6, best_before=BB)]).ok
    invoice = Invoice("I1", "SUP", "1", D1, (InvoiceLine("L1", "MILK", D(6), D(6), D(4), best_before=BB),))
    result = post_invoice(led, invoice, None, acknowledged=[("NO_PURCHASE_ORDER", None)], dated_skus={"MILK"}, lots=lots)
    assert not result.ok and "already received through the daily receipts file" in result.errors[0]
    assert led.balance("MILK") == D(16) and len(lots.lots("MILK")) == 1


# ---------------------------------------------------------------- invoices

def _invoice(best_before, day=D1, sku="MILK"):
    return Invoice("I1", "SUP", "1042", day, (InvoiceLine("L1", sku, D(6), D(6), D(4), best_before=best_before),))


def test_invoice_for_dated_stock_needs_a_best_before_date(world):
    led, lots = world
    result = post_invoice(led, _invoice(None), None, dated_skus={"MILK"}, lots=lots)
    assert not result.ok and [f.code for f in result.blockers] == ["MISSING_BEST_BEFORE"]
    assert led.balance("MILK") == D(10) and lots.lots() == []


def test_invoice_best_before_must_not_predate_the_receipt(world):
    led, lots = world
    result = post_invoice(led, _invoice(D1 - timedelta(days=1)), None, dated_skus={"MILK"}, lots=lots)
    assert not result.ok and "BEST_BEFORE_BEFORE_RECEIPT" in {f.code for f in result.blockers}


def test_invoice_with_a_date_creates_the_lot(world):
    led, lots = world
    result = post_invoice(led, _invoice(BB), None, acknowledged=[("NO_PURCHASE_ORDER", None)], dated_skus={"MILK"}, lots=lots)
    assert result.ok
    (lot,) = lots.lots("MILK")
    assert lot.lot_id == "LOT-L1" and lot.best_before == BB and lot.units == D(6) and lot.source_type == "invoice"


def test_invoice_for_a_non_dated_sku_needs_no_date_and_makes_no_lot(world):
    led, lots = world
    result = post_invoice(led, _invoice(None, sku="CANS"), None, dated_skus={"MILK"}, lots=lots)
    assert result.ok and lots.lots() == [] and led.balance("CANS") == D(16)


def test_a_lot_book_is_required_when_dated_skus_are_given(world):
    led, _ = world
    with pytest.raises(ValueError, match="LotBook"):
        post_invoice(led, _invoice(BB), None, dated_skus={"MILK"})


def test_two_invoice_lines_for_one_sku_make_two_lots(world):
    led, lots = world
    lines = (InvoiceLine("L1", "MILK", D(6), D(6), D(4), best_before=date(2026, 10, 28)),
             InvoiceLine("L2", "MILK", D(6), D(6), D(4), best_before=BB))
    order = PurchaseOrder("PO1", "SUP", "Placed", (PoLine("MILK", D(12), D(0), D(4)),))
    assert post_invoice(led, Invoice("I1", "SUP", "1", D1, lines), order, dated_skus={"MILK"}, lots=lots).ok
    assert {l.lot_id for l in lots.lots("MILK")} == {"LOT-L1", "LOT-L2"}


# ---------------------------------------------------------------- manual receipt and reversal

def test_manual_receipt_requires_a_date_unless_told_otherwise(world):
    led, lots = world
    with pytest.raises(LotError, match="enter a best-before"):
        record_receipt(led, lots, sku="MILK", on=D1, units=5, source_type="manual", tracks_dates=True)
    assert led.balance("MILK") == D(10) and lots.lots() == []
    entry, lot = record_receipt(led, lots, sku="MILK", on=D1, units=5, source_type="manual", tracks_dates=True,
                                require_date=False)
    assert lot.best_before is None and lots.exceptions()


def test_a_failed_ledger_post_creates_no_lot(world):
    led, lots = world
    with pytest.raises(LedgerError):
        record_receipt(led, lots, sku="UNKNOWN", on=D1, units=5, source_type="manual", tracks_dates=True,
                       best_before=BB)
    assert lots.lots(include_voided=True) == []


def test_reversing_a_receipt_voids_its_lots(world):
    led, lots = world
    entry, lot = record_receipt(led, lots, sku="MILK", on=D1, units=5, source_type="manual", tracks_dates=True,
                                best_before=BB)
    reverse_receipt(led, lots, entry.entry_id, reason="wrong supplier")
    assert lots.lots("MILK") == [] and lots.get(lot.lot_id).status == "voided" and led.balance("MILK") == D(10)


def test_a_receipt_that_cannot_be_reversed_keeps_its_lot(world):
    led, lots = world
    entry, lot = record_receipt(led, lots, sku="MILK", on=D1, units=5, source_type="manual", tracks_dates=True,
                                best_before=BB)
    led.post("MILK", D2, "sale", 14, source_type="manual")               # stock is now 1; reversing the receipt would go negative
    with pytest.raises(LedgerError, match="negative stock"):
        reverse_receipt(led, lots, entry.entry_id, reason="x")
    assert lots.get(lot.lot_id).status == "active"


# ---------------------------------------------------------------- the lots reach the expiry logic

def test_a_csv_received_lot_now_drives_the_engines_markdown_suggestions():
    expiring = V2_TODAY + timedelta(days=3)
    led2, lots2 = Ledger(), LotBook()
    led2.post_opening("DAI-001", V2_TODAY - timedelta(days=1), 0)
    result = post_daily_receipts(led2, lots2, [rec(V2_TODAY, "DAI-001", 30, best_before=expiring)],
                                 catalog={"DAI-001": True}, opening_date=V2_TODAY - timedelta(days=1),
                                 store_today=V2_TODAY + timedelta(days=1), batch_id="B1")
    assert result.ok
    store = neutralize_store(frames_from_dataset(legacy_synth.dataset(V2_TODAY), V2_TODAY))
    store["lots"] = lots2.to_frame()                                       # what the engine reads
    report = engine.analyze(store, V2_TODAY, now_hour=9)
    suggestion = report["markdowns"][report["markdowns"].sku == "DAI-001"]
    assert list(suggestion.lot_id) == [lots2.lots("DAI-001")[0].lot_id]
    assert suggestion.iloc[0].days_left == 3 and suggestion.iloc[0].discount_pct == 0.25
    # the same receipt through V2's daily CSV path produced no lot at all (first test): nothing for the engine to see
