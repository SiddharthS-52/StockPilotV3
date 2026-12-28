"""Benchmark the engine at realistic catalogue sizes.

    python scripts/benchmark_engine.py 200 1000 5000 10000 --legacy-up-to 1000

Input frames are built in memory (no database) from the 50-SKU synthetic store replicated
k times, keeping the last 95 days of movements (all the engine can read).
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.domain import engine                                       # noqa: E402
from app.domain.legacy_names import neutralize_store                # noqa: E402
from tests.support.frames import frames_from_dataset, replicate    # noqa: E402
from tests.support.legacy import legacy_logic, legacy_synth        # noqa: E402
from tests.support.scenarios import TODAY                          # noqa: E402


def build(skus: int, history_days: int = 95):
    base = legacy_synth.dataset(TODAY)
    keep = (TODAY - timedelta(days=history_days)).isoformat()
    base["sales_history"] = base["sales_history"][base["sales_history"].date >= keep]
    base["purchases_history"] = base["purchases_history"][base["purchases_history"].date >= keep]
    k = max(1, skus // 50)
    return frames_from_dataset(replicate(base, k), TODAY)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("sizes", type=int, nargs="+")
    ap.add_argument("--legacy-up-to", type=int, default=0, help="also time the V2 engine up to this size")
    ap.add_argument("--aged-baseline-days", type=int, default=0,
                    help="pretend the stock baseline is this many days old, so every sale since then is replayed")
    args = ap.parse_args()
    print(f"{'skus':>7} {'movements':>10} {'build_s':>8} {'new_s':>8} {'v2_s':>8}")
    for n in args.sizes:
        t0 = time.perf_counter()
        store = build(n)
        if args.aged_baseline_days:
            old_baseline = (TODAY - timedelta(days=args.aged_baseline_days)).isoformat()
            store["meta"] = {**store["meta"], "baseline_date": old_baseline, "last_completed_sales_day": (TODAY - timedelta(days=1)).isoformat()}
            store["baseline"] = store["baseline"].assign(date=old_baseline, closing_units=100_000)
        neutral = neutralize_store(store)       # V2-named frames -> neutral names (not part of the timing)
        t1 = time.perf_counter()
        engine.analyze(neutral, TODAY, now_hour=9)
        t2 = time.perf_counter()
        old = ""
        if n <= args.legacy_up_to:
            legacy_logic.analyze(store, TODAY, now_hour=9)
            old = f"{time.perf_counter() - t2:8.2f}"
        print(f"{n:>7} {len(store['movements']):>10} {t1 - t0:>8.2f} {t2 - t1:>8.2f} {old:>8}", flush=True)


if __name__ == "__main__":
    main()
