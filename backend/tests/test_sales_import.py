"""Audit fix #1: a sales day is complete only when the file really covers the catalogue."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from app.domain.ledger import Ledger
from app.domain.sales_import import (FULL_STORE_DECLARED, LISTED_ONLY, DailySalesImporter,
                                     analyze_sales_file, last_complete_sales_day)
from tests.support.legacy import legacy_store
from tests.support.scenarios import TODAY as V2_TODAY, fresh_store

OPEN = date(2026, 10, 22)
D1, D2, D3, D4 = (OPEN + timedelta(days=n) for n in (1, 2, 3, 4))      # Oct 23..26
STORE_TODAY = D4                                                         # Oct 26 is still in progress
CATALOG = [f"S{n:02d}" for n in range(1, 11)]


def rows(day, skus, units=1, price="2.00"):
    return [{"date": day.isoformat(), "sku": s, "units_sold": units, "unit_price": price} for s in skus]


@pytest.fixture
def importer():
    led = Ledger()
    for s in CATALOG:
        led.post_opening(s, OPEN, 100)
    return DailySalesImporter(led, CATALOG, OPEN)


# ---------------------------------------------------------------- the V2 bug, proven

def test_v2_marks_a_junk_sku_file_complete_the_bug_being_fixed(tmp_path):
    """Characterisation of V2: 40 real + 10 unknown SKUs counts as 50 distinct SKUs = complete."""
    db = tmp_path / "s.sqlite3"
    fresh_store(db)
    state = legacy_store.load(db)
    real = sorted(state["products"].sku)[:40]
    junk = [f"JUNK-{n}" for n in range(10)]
    day = V2_TODAY
    frame = pd.DataFrame(rows(day, real, units=0) + rows(day, junk, units=1)).rename(          # zero rows: some demo SKUs are out of stock
        columns={"unit_price": "unit_price_cad"})                                                 # V2 file format (still accepted)
    legacy_store.import_daily(sales=frame, path=db)
    assert legacy_store.load(db)["meta"]["last_completed_sales_day"] == day.isoformat()    # the bug

    report = analyze_sales_file(frame.to_dict("records"), state["products"].sku, opening_date=day - timedelta(days=1),
                                store_today=day + timedelta(days=1))
    assert report.days[day].status == "partial"
    assert len(report.days[day].missing) == 10
    assert len(report.unknown) == 10 and report.complete_days == frozenset()


# ---------------------------------------------------------------- listed_only rule

def test_all_catalogue_skus_listed_including_zero_rows_is_complete(importer):
    zero_row = rows(D1, ["S01"], units=0)
    result = importer.post_file("B1", rows(D1, CATALOG[1:], units=2) + zero_row, store_today=STORE_TODAY)
    assert result.ok and result.report.days[D1].status == "complete"
    assert importer.last_complete_sales_day == D1


def test_one_missing_sku_makes_the_day_partial_and_names_it(importer):
    result = importer.post_file("B1", rows(D1, CATALOG[:-1]), store_today=STORE_TODAY)
    day = result.report.days[D1]
    assert result.ok and day.status == "partial" and day.missing == ("S10",)
    assert importer.last_complete_sales_day == OPEN


def test_unknown_skus_never_count_towards_completeness(importer):
    junk = rows(D1, [f"X{n}" for n in range(5)])
    result = importer.post_file("B1", rows(D1, CATALOG[:5]) + junk, store_today=STORE_TODAY)
    assert result.report.days[D1].status == "partial"
    assert result.quarantined == 5 and len(importer.quarantined) == 5
    assert set(importer.ledger.balances()) == set(CATALOG)             # unknown SKUs never reach the ledger


def test_all_catalogue_skus_plus_unknown_ones_is_complete_and_quarantines_the_unknown(importer):
    result = importer.post_file("B1", rows(D1, CATALOG) + rows(D1, ["NEW-1"], price="3.50"), store_today=STORE_TODAY)
    assert result.report.days[D1].status == "complete"
    assert [u.sku for u in importer.quarantined] == ["NEW-1"]


def test_partial_file_never_changes_skus_it_does_not_list(importer):
    importer.post_file("B1", rows(D1, CATALOG, units=3), store_today=STORE_TODAY)
    result = importer.post_file("B2", rows(D1, ["S01"], units=5), store_today=STORE_TODAY)
    assert result.ok
    assert importer.ledger.balance("S01") == Decimal("95.000")
    assert importer.ledger.balance("S02") == Decimal("97.000")          # untouched by the partial file
    assert importer.last_complete_sales_day == D1                        # and the day stays complete


# ---------------------------------------------------------------- declared full-store mode (Q1)

def test_declared_full_store_file_treats_unlisted_skus_as_zero_and_cancels_earlier_sales(importer):
    importer.post_file("B1", rows(D1, CATALOG, units=3), store_today=STORE_TODAY)
    assert importer.ledger.balance("S10") == Decimal("97.000")
    result = importer.post_file("B2", rows(D1, CATALOG[:9], units=3), store_today=STORE_TODAY, mode=FULL_STORE_DECLARED)
    day = result.report.days[D1]
    assert day.status == "complete" and day.zeroed == ("S10",)
    assert importer.ledger.balance("S10") == Decimal("100.000")          # the earlier S10 sale was cancelled
    assert result.ledger_summary["reversed"] == 1
    assert any(e.source_type == "reversal" and e.sku == "S10" for e in importer.ledger.entries)   # and is auditable


def test_declared_mode_makes_a_pos_export_that_lists_only_sold_items_usable(importer):
    result = importer.post_file("B1", rows(D1, ["S01", "S02"]), store_today=STORE_TODAY, mode=FULL_STORE_DECLARED)
    assert result.report.days[D1].status == "complete" and len(result.report.days[D1].zeroed) == 8
    assert importer.last_complete_sales_day == D1


def test_the_same_partial_file_in_default_mode_is_not_complete(importer):
    result = importer.post_file("B1", rows(D1, ["S01", "S02"]), store_today=STORE_TODAY)
    assert result.report.days[D1].status == "partial" and importer.last_complete_sales_day == OPEN


# ---------------------------------------------------------------- unfinished days

@pytest.mark.parametrize("mode", [LISTED_ONLY, FULL_STORE_DECLARED])
def test_today_is_never_complete_and_never_zeroes_anything(importer, mode):
    importer.post_file("B1", rows(D4, CATALOG, units=2), store_today=D4)           # sales so far today
    result = importer.post_file("B2", rows(D4, ["S01"], units=3), store_today=D4, mode=mode)
    assert result.report.days[D4].status == "in_progress" and result.report.days[D4].zeroed == ()
    assert importer.ledger.balance("S02") == Decimal("98.000")
    assert importer.last_complete_sales_day == OPEN


def test_future_dates_are_rejected(importer):
    result = importer.post_file("B1", rows(D4 + timedelta(days=1), CATALOG), store_today=STORE_TODAY)
    assert not result.ok and "in the future" in result.errors[0]


# ---------------------------------------------------------------- last complete day

def test_last_complete_day_stops_at_the_first_gap():
    assert last_complete_sales_day(OPEN, {D1, D3}) == D1               # Oct 24 missing: unknown, not zero
    assert last_complete_sales_day(OPEN, {D1, D2, D3}) == D3
    assert last_complete_sales_day(OPEN, {D2, D3}) == OPEN
    assert last_complete_sales_day(OPEN, set()) == OPEN


def test_filling_the_gap_advances_the_marker_through_the_later_days(importer):
    importer.post_file("B1", rows(D1, CATALOG), store_today=STORE_TODAY)
    importer.post_file("B2", rows(D3, CATALOG), store_today=STORE_TODAY)
    assert importer.last_complete_sales_day == D1
    importer.post_file("B3", rows(D2, CATALOG), store_today=STORE_TODAY)
    assert importer.last_complete_sales_day == D3


# ---------------------------------------------------------------- bad files change nothing

@pytest.mark.parametrize("bad,message", [
    ({"date": "2026-10-23", "sku": "", "units_sold": 1, "unit_price": "2"}, "sku is empty"),
    ({"date": "23/10/2026", "sku": "S01", "units_sold": 1, "unit_price": "2"}, "YYYY-MM-DD"),
    ({"date": "2026-10-22", "sku": "S01", "units_sold": 1, "unit_price": "2"}, "not after the opening"),
    ({"date": "2026-10-23", "sku": "S01", "units_sold": -1, "unit_price": "2"}, "zero or more"),
    ({"date": "2026-10-23", "sku": "S01", "units_sold": "abc", "unit_price": "2"}, "must be a number"),
    ({"date": "2026-10-23", "sku": "S01", "units_sold": 1.2345, "unit_price": "2"}, "decimal places"),
    ({"date": "2026-10-23", "sku": "S01", "units_sold": 1, "unit_price": "0"}, "greater than zero"),
    ({"date": "2026-10-23", "sku": "NOPE", "units_sold": 2, "unit_price": ""}, "needs a unit_price"),
])
def test_structural_errors_reject_the_whole_file_and_change_nothing(importer, bad, message):
    before = importer.ledger.entries
    result = importer.post_file("B1", rows(D1, CATALOG) + [bad], store_today=STORE_TODAY)
    assert not result.ok and any(message in e for e in result.errors)
    assert importer.ledger.entries == before
    assert importer.complete_days == frozenset() and importer.quarantined == ()


def test_a_file_that_would_make_stock_negative_changes_nothing_including_completeness(importer):
    result = importer.post_file("B1", rows(D1, CATALOG, units=500), store_today=STORE_TODAY)
    assert not result.ok and "negative stock" in result.errors[0]
    assert importer.complete_days == frozenset() and importer.ledger.balance("S01") == Decimal("100.000")


def test_decimal_units_and_weighted_prices(importer):
    two_rows = [{"date": D1.isoformat(), "sku": "S01", "units_sold": "1.500", "unit_price": "2.00"},
                {"date": D1.isoformat(), "sku": "S01", "units_sold": "0.500", "unit_price": "4.00"}]
    result = importer.post_file("B1", two_rows + rows(D1, CATALOG[1:]), store_today=STORE_TODAY)
    assert result.ok and result.report.warnings
    sale = [e for e in importer.ledger.entries if e.sku == "S01" and e.kind == "sale"][0]
    assert sale.delta == Decimal("-2.000") and sale.unit_price == Decimal("2.5000")


def test_case_mismatch_hint_for_unknown_skus(importer):
    result = importer.post_file("B1", rows(D1, ["s01"], price="2"), store_today=STORE_TODAY)
    assert result.report.unknown[0].possible_matches == ("S01",)


def test_corrected_complete_file_is_a_reversal_plus_new_revision_not_an_overwrite(importer):
    importer.post_file("B1", rows(D1, CATALOG, units=2), store_today=STORE_TODAY)
    result = importer.post_file("B2", rows(D1, CATALOG[:-1], units=2) + rows(D1, ["S10"], units=4), store_today=STORE_TODAY)
    assert result.ledger_summary == {"created": 1, "reversed": 1, "unchanged": 9}
    assert importer.ledger.balance("S10") == Decimal("96.000")


def test_an_empty_catalogue_is_an_error():
    report = analyze_sales_file(rows(D1, ["S01"]), [], opening_date=OPEN, store_today=STORE_TODAY)
    assert not report.ok and "no products" in report.errors[0]
