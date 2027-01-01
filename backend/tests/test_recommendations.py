"""Step 3.1 (no database): recommendations from an engine report, and snapshots that read back exactly."""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from app.domain import engine
from app.domain.recommendations import KINDS, Recommendation, recommendations_from_report
from app.domain.store_settings import StoreSettings
from app.services import analysis
from app.services.analysis import TABLES, analyze_store, fingerprint, frame_from_payload, jsonable, table_payload
from app.services.store import Store
from app.synthetic import dataset

TODAY = date(2026, 10, 23)
SETTINGS = StoreSettings("America/Toronto", "CAD")


@pytest.fixture(scope="module")
def store():
    return Store.onboard(SETTINGS, dataset(TODAY), clock=SETTINGS.clock(lambda: datetime(2026, 10, 23, 14, 0, tzinfo=timezone.utc)))


@pytest.fixture(scope="module")
def engine_store(store):
    return store.engine_store()


@pytest.fixture(scope="module")
def report(engine_store):
    return engine.analyze(engine_store, TODAY, 10, 0)


@pytest.fixture(scope="module")
def recs(report):
    return recommendations_from_report(report)


# ---------------------------------------------------------------- recommendations

def test_every_actionable_row_becomes_one_recommendation_of_the_right_kind(report, recs):
    assert Counter(r.kind for r in recs) == {"reorder": len(report["order_lines"]), "markdown": len(report["markdowns"]), "price": len(report["margins"]),
                                              "count": len(report["counts"]), "silent_check": len(report["silent"]), "data_issue": len(report["issues"])}
    assert len(recs) == 84 and set(r.kind for r in recs) == set(KINDS)


def test_subjects_are_unique_per_kind_so_the_same_advice_is_recognised_across_runs(recs):
    keys = [(r.kind, r.subject_key) for r in recs]
    assert len(keys) == len(set(keys))
    reorder = next(r for r in recs if r.kind == "reorder")
    assert reorder.subject_key == f"{reorder.supplier_id}:{reorder.sku}" and reorder.sku and reorder.supplier_id
    assert next(r for r in recs if r.kind == "markdown").subject_key.startswith("LOT")


def test_recommendations_are_ordered_by_kind_then_importance(recs):
    kinds = [KINDS.index(r.kind) for r in recs]
    assert kinds == sorted(kinds)
    for kind in KINDS:
        priorities = [r.priority for r in recs if r.kind == kind]
        assert priorities == sorted(priorities, reverse=True)


def test_a_critical_product_is_ordered_before_any_that_is_not(report, recs):
    critical = set(report["skus"][report["skus"].critical].sku)
    reorders = [r for r in recs if r.kind == "reorder"]
    flags = [r.sku in critical for r in reorders]
    assert any(flags) and flags == sorted(flags, reverse=True)


def test_the_payload_is_the_engine_row_unchanged_and_plain_json(report, recs):
    for rec in recs:
        json.dumps(rec.payload, allow_nan=False)                                   # no numpy types, no NaN
    reorder = next(r for r in recs if r.kind == "reorder")
    row = report["order_lines"][(report["order_lines"].sku == reorder.sku) & (report["order_lines"].supplier_id == reorder.supplier_id)].iloc[0]
    assert reorder.payload == {k: (v.item() if hasattr(v, "item") else v) for k, v in row.items()}
    assert reorder.detail == row["reason"] and str(int(row["order_units"])) in reorder.title and row["supplier_name"] in reorder.title


def test_an_empty_report_gives_no_recommendations(report):
    empty = {name: (report[name].iloc[0:0] if isinstance(report[name], pd.DataFrame) else report[name]) for name in report}
    assert recommendations_from_report(empty) == []


def test_missing_values_in_a_row_become_none_not_nan(report):
    report = {**report, "issues": report["issues"].assign(impact=np.nan, sku=None)}
    issues = [r for r in recommendations_from_report(report) if r.kind == "data_issue"]
    assert issues and all(r.priority == 0.0 and r.sku is None and r.payload["impact"] is None for r in issues)


# ---------------------------------------------------------------- snapshots

def test_every_table_reads_back_exactly_after_a_trip_through_json(report):
    for name in TABLES:
        payload = json.loads(json.dumps(table_payload(report[name]), allow_nan=False))
        pd.testing.assert_frame_equal(report[name].reset_index(drop=True), frame_from_payload(payload), check_exact=True)


def test_an_empty_table_keeps_its_columns(report):
    empty = report["silent"].iloc[0:0]
    back = frame_from_payload(table_payload(empty))
    assert list(back.columns) == list(empty.columns) and len(back) == 0


def test_nan_and_numpy_values_become_plain_json():
    assert jsonable({"a": np.float64("nan"), "b": np.int64(3), "c": [np.float32(1.5), float("inf")], "d": "x"}) == {"a": None, "b": 3, "c": [1.5, None], "d": "x"}


def test_the_analysis_bundles_tables_summary_quality_and_recommendations(engine_store, report):
    result = analyze_store(engine_store, TODAY, 10, 0)
    assert set(result.tables) == set(TABLES) and result.sku_count == 50 and len(result.recommendations) == 84
    assert result.summary == jsonable(report["summary"]) and result.quality == jsonable(report["quality"]) and result.duration_ms >= 0
    json.dumps(result.summary, allow_nan=False)


# ---------------------------------------------------------------- the fingerprint

def test_the_same_inputs_give_the_same_fingerprint_and_anything_that_matters_changes_it(engine_store):
    base = fingerprint(engine_store, TODAY, 10, 0)
    assert base == fingerprint(engine_store, TODAY, 10, 0) and len(base) == 64
    assert fingerprint(engine_store, TODAY, 11, 0) != base and fingerprint(engine_store, TODAY, 10, 1) != base
    assert fingerprint(engine_store, date(2026, 10, 24), 10, 0) != base

    changed = {**engine_store, "movements": engine_store["movements"].copy()}
    changed["movements"].loc[changed["movements"].index[-1], "units"] += 1
    assert fingerprint(changed, TODAY, 10, 0) != base                                         # one unit of one movement
    priced = {**engine_store, "products": engine_store["products"].assign(unit_price=lambda d: d.unit_price + 0.01)}
    assert fingerprint(priced, TODAY, 10, 0) != base
    dropped = {**engine_store, "lots": engine_store["lots"].iloc[1:]}
    assert fingerprint(dropped, TODAY, 10, 0) != base
    assert fingerprint({**engine_store, "meta": {**engine_store["meta"], "store_name": "Other"}}, TODAY, 10, 0) != base


def test_a_new_engine_version_is_a_new_run(engine_store, monkeypatch):
    base = fingerprint(engine_store, TODAY, 10, 0)
    monkeypatch.setattr(analysis, "ENGINE_VERSION", "engine-next")
    assert fingerprint(engine_store, TODAY, 10, 0) != base


def test_a_critical_product_outranks_a_non_critical_one_even_with_more_days_of_cover(report):
    skus = report["skus"].copy()
    skus["critical"], skus["days_cover"] = False, 0.0
    chosen = report["order_lines"].sku.iloc[-1]
    skus.loc[skus.sku == chosen, ["critical", "days_cover"]] = [True, 6.0]               # critical, but with more cover than every other product
    recs = [r for r in recommendations_from_report({**report, "skus": skus}) if r.kind == "reorder"]
    assert recs[0].sku == chosen and recs[0].priority > recs[1].priority + 900


def test_among_equally_critical_products_the_one_with_less_cover_comes_first(report):
    skus = report["skus"].copy()
    skus["critical"] = False
    skus["days_cover"] = [float(i) for i in range(len(skus))]
    recs = [r for r in recommendations_from_report({**report, "skus": skus}) if r.kind == "reorder"]
    covers = [skus.set_index("sku").loc[r.sku, "days_cover"] for r in recs]
    assert covers == sorted(covers)
