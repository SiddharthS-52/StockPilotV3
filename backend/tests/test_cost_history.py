"""Audit fix #4: every cost change leaves an event (old, new, source, date, actor)."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from app.domain import engine
from app.domain.cost_history import CostBook, HistoryError, PriceBook
from app.domain.ledger import Ledger
from app.domain.lots import LotBook, record_receipt, reverse_receipt
from app.domain.receipts_import import post_daily_receipts
from app.domain.receiving import Invoice, InvoiceLine, PoLine, PurchaseOrder, post_invoice
from tests.support.frames import frames_from_dataset
from app.domain.legacy_names import neutralize_store
from tests.support.legacy import legacy_store, legacy_synth
from tests.support.scenarios import TODAY as V2_TODAY, fresh_store

D = Decimal
OPEN = date(2026, 10, 22)
D1, D2, D3 = (OPEN + timedelta(days=n) for n in (1, 2, 3))
STORE_TODAY = date(2026, 10, 30)


def set_cost(book, sku, value, day, **kw):
    kw.setdefault("source_type", "manual")
    kw.setdefault("actor", "owner")
    return book.set(sku, value, effective_on=day, **kw)


# ---------------------------------------------------------------- the V2 gap, proven

def test_v2_overwrites_cost_in_three_places_and_records_neither_old_value_nor_actor(tmp_path):
    db = tmp_path / "s.sqlite3"
    fresh_store(db)
    state = legacy_store.load(db)
    cost = lambda sku: legacy_store.load(db)["products"].set_index("sku").unit_cost_cad[sku]
    assert pd.isna(cost("KIT-005")) and cost("DAI-001") == 4.3

    legacy_store.update_cost("KIT-005", 4.25, path=db)                                   # path 1: manual fix
    receipts = pd.DataFrame([{"date": V2_TODAY.isoformat(), "sku": "DAI-001", "units_received": 6, "unit_cost_cad": 4.9}])
    legacy_store.import_daily(receipts=receipts, path=db)                                # path 2: daily receipts
    assert cost("KIT-005") == 4.25 and cost("DAI-001") == 4.9

    pending = state["invoices"][(state["invoices"].supplier_id == "SUP-05") & (state["invoices"].status == "Pending")].iloc[0]
    lines = state["invoice_lines"][state["invoice_lines"].invoice_id == pending.invoice_id]
    legacy_store.post_invoice(pending.invoice_id, lines[["line_id", "sku", "qty_received", "unit_cost_cad", "best_before"]], path=db)
    assert cost("CLN-002") == float(lines.set_index("sku").unit_cost_cad["CLN-002"])     # path 3: invoice

    frames = legacy_store.load(db)
    assert not [name for name in frames if "cost" in name]                               # no cost history table exists
    people = {"actor", "user", "created_by", "approved_by", "changed_by"}
    assert not [(t, c) for t, f in frames.items() if hasattr(f, "columns") for c in f.columns if c in people]   # nobody recorded anywhere
    assert frames["price_changes"].empty                                                  # (price_changes exists, but only for prices)


# ---------------------------------------------------------------- the event itself

def test_an_event_records_old_new_source_date_actor_and_reference():
    book = CostBook()
    first = set_cost(book, "MILK", "4.00", D1, source_type="invoice", source_ref="L1", ledger_entry_id=7, actor="u-1")
    second = set_cost(book, "MILK", "4.50", D2, source_type="invoice", source_ref="L9", actor="u-2")
    assert (first.old_value, first.new_value) == (None, D("4.0000"))
    assert (second.old_value, second.new_value) == (D("4.0000"), D("4.5000"))
    assert (second.effective_on, second.source_type, second.source_ref, second.actor) == (D2, "invoice", "L9", "u-2")
    assert (first.ledger_entry_id, first.attribute) == (7, "unit_cost")
    assert book.current("MILK") == D("4.5000") and [e.event_id for e in book.history("MILK")] == [0, 1]


def test_setting_the_value_already_in_force_is_not_an_event():
    book = CostBook()
    set_cost(book, "MILK", "4.00", D1)
    assert set_cost(book, "MILK", "4.0000", D2) is None and len(book.events) == 1


@pytest.mark.parametrize("value", [0, -1, "abc", "nan", "inf", "4.00001"])
def test_bad_values_are_rejected(value):
    with pytest.raises(HistoryError):
        set_cost(CostBook(), "MILK", value, D1)


def test_actor_is_mandatory_and_sources_are_controlled():
    book = CostBook()
    for kw in ({"actor": ""}, {"actor": "   "}):
        with pytest.raises(HistoryError, match="actor is required"):
            set_cost(book, "MILK", "4", D1, **kw)
    with pytest.raises(HistoryError, match="source_type"):
        set_cost(book, "MILK", "4", D1, source_type="whim")
    with pytest.raises(HistoryError, match="source_type"):
        set_cost(book, "MILK", "4", D1, source_type="revert")
    with pytest.raises(HistoryError, match="sku"):
        set_cost(book, " ", "4", D1)
    assert book.events == ()


def test_events_cannot_be_changed_or_removed():
    book = CostBook()
    event = set_cost(book, "MILK", "4", D1)
    with pytest.raises(Exception):
        event.new_value = D(99)
    assert isinstance(book.events, tuple) and not any(hasattr(book, n) for n in ("delete", "update", "remove", "edit"))


# ---------------------------------------------------------------- effective dates

def test_a_late_entered_older_cost_fixes_history_without_overwriting_the_newer_cost():
    book = CostBook()
    set_cost(book, "MILK", "4.00", date(2026, 10, 20))
    set_cost(book, "MILK", "5.00", date(2026, 10, 25))
    late = set_cost(book, "MILK", "4.50", date(2026, 10, 22), source_type="invoice")      # an old invoice posted late
    assert late.old_value == D("4.0000")                                                   # replaces what was in force that day
    assert book.current("MILK") == D("5.0000")                                             # today's cost is untouched
    assert book.as_of("MILK", date(2026, 10, 23)) == D("4.5000")
    assert book.as_of("MILK", date(2026, 10, 21)) == D("4.0000") and book.as_of("MILK", date(2026, 10, 19)) is None


def test_two_changes_on_one_day_the_later_recorded_wins():
    book = CostBook()
    set_cost(book, "MILK", "4.00", D1)
    set_cost(book, "MILK", "4.20", D2)
    set_cost(book, "MILK", "4.60", D2)
    assert book.current("MILK") == D("4.6000") and book.history("MILK")[-1].old_value == D("4.2000")


def test_seed_records_starting_costs_and_skips_missing_ones():
    book = CostBook()
    assert book.seed({"A": "2.00", "B": None, "C": "3.50"}, on=OPEN, actor="migration", source_type="migration") == 2
    assert book.seed({"A": "2.00"}, on=OPEN, actor="migration", source_type="migration") == 0     # repeat is silent
    assert book.missing(["A", "B", "C"]) == ["B"] and book.current_values() == {"A": D("2.0000"), "C": D("3.5000")}


# ---------------------------------------------------------------- reverting

def test_reverting_the_current_event_restores_the_old_cost_and_keeps_both_on_record():
    book = CostBook()
    set_cost(book, "MILK", "4.00", D1)
    bad = set_cost(book, "MILK", "9.00", D2)
    fix = book.revert(bad.event_id, actor="owner", reason="typo")
    assert fix.reverts == bad.event_id and fix.source_type == "revert" and fix.note == "typo"
    assert book.current("MILK") == D("4.0000") and len(book.history("MILK")) == 3
    with pytest.raises(HistoryError, match="already reverted"):
        book.revert(bad.event_id, actor="owner", reason="again")
    with pytest.raises(HistoryError, match="cannot itself be reverted"):
        book.revert(fix.event_id, actor="owner", reason="undo the undo")


def test_reverting_an_event_that_a_newer_one_replaced_only_corrects_its_own_days():
    book = CostBook()
    set_cost(book, "MILK", "4.00", date(2026, 10, 20))
    old = set_cost(book, "MILK", "4.50", date(2026, 10, 22))
    set_cost(book, "MILK", "5.00", date(2026, 10, 25))
    book.revert(old.event_id, actor="owner", reason="wrong invoice")
    assert book.as_of("MILK", date(2026, 10, 23)) == D("4.0000") and book.current("MILK") == D("5.0000")


def test_reverting_an_event_that_no_longer_decides_its_day_does_nothing():
    book = CostBook()
    first = set_cost(book, "MILK", "4.50", D2)
    set_cost(book, "MILK", "4.80", D2)                                                      # same day, recorded later
    assert book.revert(first.event_id, actor="owner", reason="x") is None
    assert book.current("MILK") == D("4.8000")


def test_reverting_a_first_cost_returns_the_product_to_missing():
    book = CostBook()
    first = set_cost(book, "MILK", "4.00", D1)
    book.revert(first.event_id, actor="owner", reason="entered on the wrong product")
    assert book.current("MILK") is None and book.missing(["MILK"]) == ["MILK"]


# ---------------------------------------------------------------- receipt paths all leave events

@pytest.fixture
def world():
    led, lots, costs = Ledger(), LotBook(), CostBook()
    for sku in ("MILK", "EGGS"):
        led.post_opening(sku, OPEN, 10)
    costs.seed({"MILK": "4.00", "EGGS": "3.00"}, on=OPEN, actor="migration", source_type="migration")
    return led, lots, costs


def _invoice(cost, day=D1, line="L1", sku="MILK"):
    return Invoice("I1", "SUP", "1042", day, (InvoiceLine(line, sku, D(6), D(6), D(cost)),))


def test_invoice_posting_records_a_cost_event_linked_to_the_receipt(world):
    led, lots, costs = world
    result = post_invoice(led, _invoice("4.40"), None, acknowledged=[("NO_PURCHASE_ORDER", None), ("PRICE_VARIANCE", "MILK")],
                          costs=costs, actor="owner-1")
    (event,) = result.cost_events
    assert (event.old_value, event.new_value, event.source_type, event.source_ref, event.actor) == (
        D("4.0000"), D("4.4000"), "invoice", "L1", "owner-1")
    assert event.ledger_entry_id == result.entry_ids[0] and event.effective_on == D1
    assert costs.current("MILK") == D("4.4000")


def test_invoice_at_the_same_cost_makes_no_event(world):
    led, lots, costs = world
    result = post_invoice(led, _invoice("4.00"), None, acknowledged=[("NO_PURCHASE_ORDER", None)], costs=costs, actor="u")
    assert result.ok and result.cost_events == () and len(costs.events) == 2


def test_an_actor_is_required_when_costs_are_updated(world):
    led, lots, costs = world
    with pytest.raises(ValueError, match="actor"):
        post_invoice(led, _invoice("4.40"), None, costs=costs)


def test_a_blocked_or_failed_invoice_changes_no_cost(world):
    led, lots, costs = world
    blocked = post_invoice(led, _invoice("9.00"), None, costs=costs, actor="u")             # needs acknowledgement
    assert not blocked.ok and costs.current("MILK") == D("4.0000")
    broken = Invoice("I2", "SUP", "2", D1, (InvoiceLine("L9", "GHOST", D(1), D(1), D("5")),))   # no opening balance
    failed = post_invoice(led, broken, None, acknowledged=[("NO_PURCHASE_ORDER", None)], costs=costs, actor="u")
    assert not failed.ok and "GHOST" not in costs.current_values()


def _csv(day, sku, units, cost):
    return [{"date": day.isoformat(), "sku": sku, "units_received": units, "unit_cost": cost}]


def _file(world, rows, batch, **kw):
    led, lots, costs = world
    return post_daily_receipts(led, lots, rows, catalog={"MILK": False, "EGGS": False}, opening_date=OPEN,
                               store_today=STORE_TODAY, batch_id=batch, costs=costs, actor="uploader", **kw)


def test_daily_receipts_file_records_cost_changes_and_stays_silent_on_re_upload(world):
    led, lots, costs = world
    first = _file(world, _csv(D1, "MILK", 6, "4.60"), "B1")
    assert first.ok and first.cost_events == 1
    event = costs.history("MILK")[-1]
    assert (event.old_value, event.new_value, event.source_type, event.source_ref, event.actor) == (
        D("4.0000"), D("4.6000"), "receipt_import", "B1", "uploader")
    again = _file(world, _csv(D1, "MILK", 6, "4.60"), "B2")
    assert again.cost_events == 0 and len(costs.history("MILK")) == 2
    corrected = _file(world, _csv(D1, "MILK", 6, "4.70"), "B3")
    assert corrected.cost_events == 1 and costs.history("MILK")[-1].old_value == D("4.6000")
    assert _file(world, _csv(D1, "MILK", 8, "4.70"), "B4").cost_events == 0                  # quantity-only fix: cost unchanged


def test_a_receipts_file_without_costs_changes_no_cost(world):
    led, lots, costs = world
    result = _file(world, [{"date": D1.isoformat(), "sku": "MILK", "units_received": 6}], "B1")
    assert result.ok and result.cost_events == 0 and costs.current("MILK") == D("4.0000")


def test_reversing_a_receipt_reverts_the_cost_it_set(world):
    led, lots, costs = world
    entry, _ = record_receipt(led, lots, sku="MILK", on=D1, units=6, source_type="manual", tracks_dates=False, unit_cost="4.50")
    costs.set("MILK", "4.50", effective_on=D1, source_type="manual", actor="owner", ledger_entry_id=entry.entry_id)
    reverse_receipt(led, lots, entry.entry_id, reason="wrong supplier", costs=costs, actor="owner")
    assert costs.current("MILK") == D("4.0000")
    assert [e.source_type for e in costs.history("MILK")][-2:] == ["manual", "revert"]


def test_reversing_an_older_receipt_does_not_undo_a_newer_cost(world):
    led, lots, costs = world
    e1, _ = record_receipt(led, lots, sku="MILK", on=D1, units=6, source_type="manual", tracks_dates=False, unit_cost="4.50")
    costs.set("MILK", "4.50", effective_on=D1, source_type="manual", actor="owner", ledger_entry_id=e1.entry_id)
    costs.set("MILK", "5.00", effective_on=D3, source_type="manual", actor="owner")
    reverse_receipt(led, lots, e1.entry_id, reason="x", costs=costs, actor="owner")
    assert costs.current("MILK") == D("5.0000") and costs.as_of("MILK", D2) == D("4.0000")


def test_reversing_one_receipt_leaves_the_cost_changes_of_other_receipts_alone(world):
    led, lots, costs = world
    e1, _ = record_receipt(led, lots, sku="MILK", on=D1, units=6, source_type="manual", tracks_dates=False, unit_cost="4.50")
    e2, _ = record_receipt(led, lots, sku="MILK", on=D2, units=6, source_type="manual", tracks_dates=False, unit_cost="4.80")
    costs.set("MILK", "4.50", effective_on=D1, source_type="manual", actor="o", ledger_entry_id=e1.entry_id)
    costs.set("MILK", "4.80", effective_on=D2, source_type="manual", actor="o", ledger_entry_id=e2.entry_id)
    reverse_receipt(led, lots, e1.entry_id, reason="wrong", costs=costs, actor="o")
    assert costs.current("MILK") == D("4.8000") and costs.as_of("MILK", D1) == D("4.0000")


# ---------------------------------------------------------------- prices use the same rules

def test_price_history_follows_the_same_rules():
    prices = PriceBook()
    event = prices.set("MILK", "5.49", effective_on=D1, source_type="manual", actor="owner")
    assert event.attribute == "unit_price" and prices.set("MILK", "5.49", effective_on=D2, source_type="manual", actor="owner") is None
    prices.set("MILK", "5.99", effective_on=D2, source_type="manual", actor="owner", approved_by="owner")
    assert prices.history("MILK")[-1].approved_by == "owner" and prices.current("MILK") == D("5.9900")


# ---------------------------------------------------------------- costs reach the margin logic

def test_a_recorded_cost_change_drives_the_engines_margin_proposals():
    store = neutralize_store(frames_from_dataset(legacy_synth.dataset(V2_TODAY), V2_TODAY))
    assert "CAN-001" not in set(engine.analyze(store, V2_TODAY, now_hour=9)["margins"].sku)
    costs = CostBook()
    costs.set("CAN-001", "3.00", effective_on=V2_TODAY, source_type="invoice", actor="owner")
    products = store["products"].copy()
    products.loc[products.sku == "CAN-001", "unit_cost"] = float(costs.current("CAN-001"))
    store["products"] = products
    margins = engine.analyze(store, V2_TODAY, now_hour=9)["margins"]
    assert margins.set_index("sku").loc["CAN-001", "unit_cost"] == 3.0
