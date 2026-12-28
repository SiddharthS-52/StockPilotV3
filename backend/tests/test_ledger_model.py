"""Executable examples for ADR 0003: re-upload, correction, backdated sale, plus rules and
a randomised comparison with V2's daily-import behaviour."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from app.domain.ledger import Entry, Ledger, LedgerError
from tests.support.legacy import legacy_store
from tests.support.scenarios import TODAY, fresh_store

OPEN = date(2026, 10, 22)
D1, D2, D3 = OPEN + timedelta(days=1), OPEN + timedelta(days=2), OPEN + timedelta(days=3)


def D(x) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.001"))


@pytest.fixture
def ledger():
    led = Ledger()
    led.post_opening("MILK", OPEN, 20)
    led.post_opening("EGGS", OPEN, 5)
    return led


# ---------------------------------------------------------------- example 1: re-upload

def test_reuploading_the_same_file_changes_nothing(ledger):
    rows = [(D1, "MILK", 4, "5.49"), (D1, "EGGS", 2, "5.99")]
    first = ledger.import_batch("B1", "sale", rows)
    n = len(ledger.entries)
    second = ledger.import_batch("B2", "sale", rows)
    assert first == {"created": 2, "reversed": 0, "unchanged": 0}
    assert second == {"created": 0, "reversed": 0, "unchanged": 2}
    assert len(ledger.entries) == n                       # nothing appended
    assert ledger.balance("MILK") == D(16)


# ---------------------------------------------------------------- example 2: correction

def test_corrected_file_reverses_old_entry_and_posts_next_revision(ledger):
    ledger.import_batch("B1", "sale", [(D1, "MILK", 4, "5.49")])
    result = ledger.import_batch("B2", "sale", [(D1, "MILK", 6, "5.49")])   # the POS export was wrong
    assert result == {"created": 1, "reversed": 1, "unchanged": 0}
    milk = [e for e in ledger.entries if e.sku == "MILK" and e.kind != "opening"]
    assert [(e.source_type, e.delta, e.revision) for e in milk] == [
        ("daily_import", D(-4), 1), ("reversal", D(4), 1), ("daily_import", D(-6), 2)]
    assert ledger.balance("MILK") == D(14)
    assert ledger.balance("MILK", known_at=milk[0].seq) == D(16)             # what we believed before the fix
    assert ledger.effective("daily_import:2026-10-23:MILK:sale").revision == 2


def test_price_only_correction_is_also_a_correction(ledger):
    ledger.import_batch("B1", "sale", [(D1, "MILK", 4, "5.49")])
    result = ledger.import_batch("B2", "sale", [(D1, "MILK", 4, "5.99")])
    assert result == {"created": 1, "reversed": 1, "unchanged": 0}
    assert ledger.balance("MILK") == D(16)                                   # stock unchanged, price history kept


def test_replacing_with_zero_removes_the_sale_but_keeps_the_history(ledger):
    ledger.import_batch("B1", "sale", [(D1, "MILK", 4, "5.49")])
    ledger.import_batch("B2", "sale", [(D1, "MILK", 0, "5.49")])
    assert ledger.balance("MILK") == D(20)
    assert len(ledger.entries) == 4          # opening x2, sale, reversal


def test_a_complete_day_file_treats_missing_skus_as_zero(ledger):
    ledger.import_batch("B1", "sale", [(D1, "MILK", 4, "5.49"), (D1, "EGGS", 2, "5.99")])
    catalog = {"MILK", "EGGS"}
    ledger.import_batch("B2", "sale", [(D1, "MILK", 4, "5.49")], complete_days={D1: catalog})
    assert ledger.balance("EGGS") == D(5)    # EGGS were not in the full-day file, so that sale is cancelled
    ledger.import_batch("B3", "sale", [(D1, "MILK", 4, "5.49")])             # a partial file would not do that
    assert ledger.balance("MILK") == D(16)


def test_a_failed_import_changes_nothing(ledger):
    ledger.import_batch("B1", "sale", [(D1, "MILK", 4, "5.49")])
    before = ledger.entries
    with pytest.raises(LedgerError, match="negative stock"):
        ledger.import_batch("B2", "sale", [(D1, "MILK", 50, "5.49")])
    assert ledger.entries == before


# ---------------------------------------------------------------- example 3: backdated

def test_backdated_receipt_is_allowed_and_flags_the_count_it_overtakes(ledger):
    ledger.import_batch("B1", "sale", [(D1, "MILK", 4, "5.49"), (D2, "MILK", 3, "5.49")])
    count = ledger.record_count("MILK", D2, 12)          # expected 13, counted 12 -> adjustment -1
    assert count.expected == D(13) and ledger.balance("MILK") == D(12)
    assert ledger.counts_needing_review() == []
    # a delivery dated D1 is entered late (after the count)
    ledger.post("MILK", D1, "receipt", 6, source_type="invoice", unit_cost="4.30")
    assert ledger.balance("MILK") == D(18)
    assert ledger.balance("MILK", as_of=D2) == D(18)
    flagged = ledger.counts_needing_review()
    assert [(c.sku, c.counted_on) for c in flagged] == [("MILK", D2)]        # owner must re-verify; nothing auto-edited


def test_backdated_sale_that_would_make_a_past_day_negative_is_rejected(ledger):
    ledger.import_batch("B1", "sale", [(D2, "EGGS", 5, "5.99")])             # 5 in stock, so D2 (Oct 24) ends at 0
    with pytest.raises(LedgerError, match="negative stock on 2026-10-24"):
        ledger.import_batch("B2", "sale", [(D1, "EGGS", 1, "5.99")])         # a sale on Oct 23 would leave Oct 24 at -1
    assert ledger.balance("EGGS") == D(0)                                    # unchanged


def test_backdated_entry_before_the_opening_balance_is_rejected(ledger):
    with pytest.raises(LedgerError, match="on or after the opening balance"):
        ledger.post("MILK", OPEN - timedelta(days=1), "sale", 1, source_type="manual")


def test_count_expected_stock_is_as_of_the_counted_day_not_today(ledger):
    ledger.import_batch("B1", "sale", [(D1, "MILK", 4, "5.49"), (D3, "MILK", 5, "5.49")])
    count = ledger.record_count("MILK", D1, 16)
    assert count.expected == D(16) and count.entry_id is None                # V2 would have compared with 11


# ---------------------------------------------------------------- rules

def test_entries_are_immutable_and_there_is_no_delete(ledger):
    entry = ledger.entries[0]
    with pytest.raises(Exception):
        entry.delta = D(999)                                                 # frozen dataclass
    assert not any(hasattr(ledger, name) for name in ("delete", "update", "remove", "edit"))
    assert isinstance(ledger.entries, tuple)


def test_an_entry_can_be_reversed_only_once_and_reversals_cannot_be_reversed(ledger):
    sale = ledger.post("MILK", D1, "sale", 2, source_type="manual")
    rev = ledger.reverse(sale.entry_id, reason="entered twice")
    assert ledger.balance("MILK") == D(20)
    with pytest.raises(LedgerError, match="already reversed"):
        ledger.reverse(sale.entry_id, reason="again")
    with pytest.raises(LedgerError, match="cannot be reversed"):
        ledger.reverse(rev.entry_id, reason="undo the undo")


def test_reversing_a_receipt_cannot_create_negative_stock(ledger):
    receipt = ledger.post("MILK", D1, "receipt", 10, source_type="invoice")
    ledger.import_batch("B1", "sale", [(D2, "MILK", 28, "5.49")])
    with pytest.raises(LedgerError, match="negative stock"):
        ledger.reverse(receipt.entry_id, reason="wrong supplier")


def test_history_entries_never_change_stock(ledger):
    ledger.post_history("MILK", OPEN - timedelta(days=5), "sale", 3, unit_price="5.49")
    assert ledger.balance("MILK") == D(20)
    with pytest.raises(LedgerError, match="on or before the opening"):
        ledger.post_history("MILK", D1, "sale", 3)


def test_fractional_quantities_are_exact(ledger):
    ledger.post_opening("APPLES", OPEN, "10.250")
    ledger.post("APPLES", D1, "sale", "2.125", source_type="manual")
    assert ledger.balance("APPLES") == D("8.125")


def test_stock_is_derived_and_matches_the_sum_of_entries(ledger):
    ledger.import_batch("B1", "sale", [(D1, "MILK", 4, "5.49"), (D2, "MILK", 1, "5.49")])
    ledger.import_batch("B2", "sale", [(D1, "MILK", 2, "5.49")])
    assert ledger.balance("MILK") == sum(e.delta for e in ledger.entries if e.sku == "MILK")


# ---------------------------------------------------------------- V2 comparison

@pytest.mark.parametrize("seed", [1, 2, 3])
def test_matches_v2_daily_import_behaviour_over_random_reuploads(tmp_path, seed):
    """Random partial daily files (sales and receipts), re-uploaded with changes: V2's
    'replace date+SKU+type' rule and the ledger's reverse-and-repost give the same stock, and
    both reject exactly the same files."""
    db = tmp_path / "s.sqlite3"
    fresh_store(db)
    state = legacy_store.load(db)
    led = Ledger()
    for row in state["baseline"].itertuples():
        led.post_opening(row.sku, date.fromisoformat(row.date), row.closing_units)
    prices = state["products"].set_index("sku").unit_price_cad.to_dict()
    costs = state["products"].set_index("sku").unit_cost_cad.fillna(2.0).to_dict()
    skus = sorted(prices)
    rng = np.random.default_rng(seed)
    rejected = accepted = 0
    for step in range(25):
        kind = "sale" if rng.random() < 0.75 else "receipt"
        picked = rng.choice(skus, size=int(rng.integers(3, 15)), replace=False)
        day = OPEN + timedelta(days=int(rng.integers(1, 5)))
        rows = [(day, str(s), int(rng.integers(0, 40 if kind == "sale" else 15)),
                 float(prices[s] if kind == "sale" else costs[s])) for s in picked]
        frame = pd.DataFrame([{"date": d.isoformat(), "sku": s, "units_sold" if kind == "sale" else "units_received": u,
                               "unit_price_cad" if kind == "sale" else "unit_cost_cad": p} for d, s, u, p in rows])
        v2_failed = ledger_failed = False
        try:
            legacy_store.import_daily(**{("sales" if kind == "sale" else "receipts"): frame}, path=db)
        except legacy_store.StoreError:
            v2_failed = True
        try:
            led.import_batch(f"B{step}", kind, rows)
        except LedgerError:
            ledger_failed = True
        assert v2_failed == ledger_failed, f"step {step}: V2 failed={v2_failed}, ledger failed={ledger_failed}"
        rejected += v2_failed
        accepted += not v2_failed
        v2_balances = legacy_store.balances(db)
        assert {s: int(b) for s, b in led.balances().items()} == v2_balances, f"step {step}"
    # the run must have exercised real posts, rejected files and replaced (re-uploaded) rows
    assert accepted > 5 and rejected >= 1
    assert any(e.source_type == "reversal" for e in led.entries)
