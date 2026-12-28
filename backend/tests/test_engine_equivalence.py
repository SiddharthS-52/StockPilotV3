"""The optimised engine must give IDENTICAL results to V2's engine (legacy_v2/stockpilot/logic.py)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.domain import engine
from tests.support.frames import frames_from_dataset, replicate
from tests.support.legacy import legacy_logic, legacy_store, legacy_synth
from tests.support.neutral import neutralize_report, neutralize_store
from tests.support.scenarios import TODAY, assert_same_report, fresh_store, worked_store


def both(store, as_of, **kw):
    old = neutralize_report(legacy_logic.analyze(store, as_of, **kw))   # oracle first, on the untouched input
    new = engine.analyze(neutralize_store(store), as_of, **kw)
    assert_same_report(old, new)
    return new


def test_demo_store_is_identical(tmp_path):
    db = tmp_path / "s.sqlite3"
    fresh_store(db)
    report = both(legacy_store.load(db), TODAY, now_hour=9)
    assert len(report["skus"]) == 50 and len(report["order_lines"]) > 0   # not vacuously equal


@pytest.mark.parametrize("seed,k", [(1, 1), (2, 1), (3, 1), (4, 4)])
def test_worked_store_is_identical(tmp_path, seed, k):
    db = tmp_path / "s.sqlite3"
    last = worked_store(db, k=k, seed=seed)
    state = legacy_store.load(db)
    for as_of in (last, last + timedelta(days=1), last + timedelta(days=3)):
        for hour, minute in ((9, 0), (14, 59), (15, 0), (23, 59)):
            both(state, as_of, now_hour=hour, now_minute=minute)


def test_worked_store_exercises_the_interesting_paths(tmp_path):
    db = tmp_path / "s.sqlite3"
    last = worked_store(db, seed=2)
    r = both(legacy_store.load(db), last, now_hour=9)
    assert (r["skus"].pending_units > 0).any()          # placed orders count as incoming
    assert len(r["lots"]) > 0 and len(r["markdowns"]) > 0
    assert (r["skus"].cost_increase_pct.notna()).any()  # cost-change detection ran
    assert len(r["silent"]) > 0
    assert len(r["counts"]) == 0        # 12 counts were recorded today, so the daily cap of 10 is used up
    next_day = both(legacy_store.load(db), last + timedelta(days=1), now_hour=9)
    assert len(next_day["counts"]) > 0  # and the shortlist (with mismatch history) returns the next day


def test_as_of_before_last_complete_sales_day(tmp_path):
    db = tmp_path / "s.sqlite3"
    last = worked_store(db, seed=5, days=4)
    both(legacy_store.load(db), last - timedelta(days=2), now_hour=9)


def test_store_without_suppliers_lots_or_mappings(tmp_path):
    """V1-style onboarding: only the three history files, no supplier catalogue."""
    prepared = legacy_synth.dataset(TODAY)
    history = {n: prepared[n][c].copy() for n, c in {
        "sales_history": ["date", "sku", "category", "item_name", "units_sold", "unit_price_cad"],
        "purchases_history": ["date", "sku", "units_received", "unit_cost_cad"],
        "inventory_history": ["date", "sku", "opening_stock_units", "closing_stock_units"]}.items()}
    db = tmp_path / "v1.sqlite3"
    legacy_store.import_store(history, path=db, name="V1")
    r = both(legacy_store.load(db), TODAY, now_hour=9)
    assert len(r["order_lines"]) == 0 and len(r["lots"]) == 0


def test_frame_builder_matches_sqlite_store_results(tmp_path):
    """The no-database frame builder used for benchmarks gives the same answers as V2's loader."""
    data = legacy_synth.dataset(TODAY)
    db = tmp_path / "s.sqlite3"
    legacy_store.import_store(data, db)
    from_sqlite = neutralize_report(legacy_logic.analyze(legacy_store.load(db), TODAY, now_hour=9))
    built = frames_from_dataset(data, TODAY)
    built["invoices"] = legacy_store.load(db)["invoices"]      # pending-invoice count only
    from_builder = engine.analyze(neutralize_store(built), TODAY, now_hour=9)
    for key in ("skus", "categories", "silent", "order_lines", "lots", "markdowns", "margins", "counts", "issues"):
        import pandas as pd
        pd.testing.assert_frame_equal(from_sqlite[key], from_builder[key], check_exact=True, check_dtype=False)
    assert from_sqlite["quality"] == from_builder["quality"]


def test_replicated_builder_frames_are_identical_at_200_skus():
    data = replicate(legacy_synth.dataset(TODAY), 4)
    store = frames_from_dataset(data, TODAY)
    both(store, TODAY, now_hour=9)


def test_history_window_does_not_change_results():
    """Dropping movements older than ~95 days must not affect any output."""
    data = legacy_synth.dataset(TODAY)
    full = engine.analyze(neutralize_store(frames_from_dataset(data, TODAY)), TODAY, now_hour=9)
    short = engine.analyze(neutralize_store(frames_from_dataset(data, TODAY, history_days=95)), TODAY, now_hour=9)
    assert_same_report(full, short)
