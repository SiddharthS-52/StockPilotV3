"""The ported domain (synthetic generator + Store service) reproduces V2 exactly."""
from __future__ import annotations

import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from app.domain.legacy_names import neutralize_frame
from app.domain.store_settings import StoreSettings
from app.services.store import Store
from app.synthetic import dataset
from tests.support.legacy import legacy_logic, legacy_store, legacy_synth
from tests.support.neutral import neutralize_report
from tests.support.scenarios import TODAY, fresh_store

SETTINGS = StoreSettings("America/Toronto", "CAD")


def test_the_ported_generator_is_identical_to_v2s_apart_from_names():
    old, new = legacy_synth.dataset(TODAY), dataset(TODAY)
    assert set(old) == set(new)
    for name in old:
        pd.testing.assert_frame_equal(neutralize_frame(old[name]), new[name], check_exact=True)


def test_the_generator_needs_the_store_date_not_the_servers():
    with pytest.raises(TypeError):
        dataset()


def test_a_store_built_by_the_new_domain_analyses_exactly_like_v2s_store(tmp_path):
    """Onboard through V3 (ledger, catalogue, lots, quarantine, invoices) and compare EVERY analysis table with V2's."""
    db = tmp_path / "v2.sqlite3"
    fresh_store(db)
    expected = neutralize_report(legacy_logic.analyze(legacy_store.load(db), TODAY, now_hour=10))
    store = Store.onboard(SETTINGS, dataset(TODAY), clock=SETTINGS.clock(lambda: datetime(2026, 10, 23, 14, 0, tzinfo=timezone.utc)))
    actual = store.analyze()
    assert set(expected) == set(actual)
    for key, value in expected.items():
        if isinstance(value, pd.DataFrame):
            pd.testing.assert_frame_equal(value, actual[key], check_exact=True, check_dtype=False)
        else:
            assert value == actual[key], key
    assert len(actual["skus"]) == 50 and len(actual["order_lines"]) > 0       # not vacuously equal
