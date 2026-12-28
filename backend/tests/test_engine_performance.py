"""Guards the Phase 1.9 exit criterion: real catalogue sizes must analyse in seconds, not minutes.

V2 measured ~43 s at 1,000 SKUs and an extrapolated ~40 min at 5,000. Budgets here are far
looser than the measured results (about 0.7 s at 5,000, 1.4 s at 10,000) so CI noise cannot
make them flaky, but any return to quadratic behaviour fails them.
"""
from __future__ import annotations

import time
from datetime import timedelta

import pytest

from app.domain import engine
from app.domain.legacy_names import neutralize_store
from scripts.benchmark_engine import build
from tests.support.scenarios import TODAY


def timed(store) -> float:
    start = time.perf_counter()
    engine.analyze(neutralize_store(store), TODAY, now_hour=9)
    return time.perf_counter() - start


def test_5000_skus_within_budget():
    store = build(5000)
    assert len(store["products"]) == 5000
    assert timed(store) < 15


def test_10000_skus_with_a_60_day_old_baseline_within_budget():
    store = build(10000)
    old = (TODAY - timedelta(days=60)).isoformat()
    store["meta"] = {**store["meta"], "baseline_date": old}
    store["baseline"] = store["baseline"].assign(date=old, closing_units=100_000)
    assert timed(store) < 30


@pytest.mark.slow
def test_growth_is_roughly_linear():
    small, large = build(2000), build(8000)          # 4x the SKUs
    t_small, t_large = min(timed(small) for _ in range(2)), min(timed(large) for _ in range(2))
    assert t_large / t_small < 8                      # V2 grew ~30x for 4x; linear would be ~4x
