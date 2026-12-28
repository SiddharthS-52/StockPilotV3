"""Runs the unmodified V2 engine inside the function to measure feasibility."""
from __future__ import annotations

import sys
import tempfile
import time
from datetime import date
from pathlib import Path


def _ensure_engine_importable() -> str:
    try:
        import stockpilot  # noqa: F401  (vendored next to this app, see scripts/vendor_engine.py)
        return "vendored"
    except ImportError:
        legacy = Path(__file__).resolve().parents[3] / "legacy_v2"
        if legacy.is_dir():
            sys.path.insert(0, str(legacy))
            return "repo legacy_v2"
        raise


def run_engine_probe(today: date = date(2026, 10, 23)) -> dict:
    source = _ensure_engine_importable()
    from stockpilot.logic import analyze
    from stockpilot.store import load, seed_demo

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "probe.sqlite3"
        seed_demo(db, today=today)
        t1 = time.perf_counter()
        store = load(db)
        t2 = time.perf_counter()
        report = analyze(store, today, now_hour=9)
        t3 = time.perf_counter()
    return {
        "engine_source": source,
        "skus": int(len(report["skus"])),
        "order_lines": int(len(report["order_lines"])),
        "data_score": report["summary"]["data_score"],
        "seconds": {
            "seed_demo": round(t1 - t0, 3),
            "load": round(t2 - t1, 3),
            "analyze": round(t3 - t2, 3),
            "total": round(t3 - t0, 3),
        },
    }
