"""How does the UNMODIFIED V2 engine scale with catalogue size?

Replicates the 50-SKU synthetic store k times (each copy keeps its own reconciled
history), imports it, and times load() + analyze(). Real independent grocers have
roughly 5,000-30,000 SKUs. Usage: python scripts/scale_probe.py 1 10 40
"""
from __future__ import annotations

import sys
import tempfile
import time
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "legacy_v2"))
from stockpilot.logic import analyze            # noqa: E402
from stockpilot.store import import_store, load  # noqa: E402
from stockpilot.synthetic import dataset         # noqa: E402

TODAY = date(2026, 10, 23)


def replicate(data: dict, k: int) -> dict:
    if k == 1:
        return data
    out = dict(data)
    keyed = ["products", "supplier_items", "sales_history", "purchases_history", "inventory_history", "opening_lots"]
    for name in keyed:
        frames = []
        for i in range(k):
            f = data[name].copy()
            f["sku"] = f["sku"] + f"-{i}"
            if name == "products":
                f["barcode"] = f["barcode"].astype(str) + f"{i:04d}"
            if name == "supplier_items":
                f["supplier_sku"] = f["supplier_sku"] + f"-{i}"
            for col in ("transaction_id", "receipt_id", "lot_id"):
                if col in f:
                    f[col] = f[col].astype(str) + f"-{i}"
            frames.append(f)
        out[name] = pd.concat(frames, ignore_index=True)
    out["data_quality_examples"] = pd.DataFrame(columns=data["data_quality_examples"].columns)
    out["invoice_lines_example"] = pd.DataFrame(columns=data["invoice_lines_example"].columns)
    return out


def main(factors: list[int]) -> None:
    base = dataset(TODAY)
    print(f"{'skus':>7} {'import_s':>9} {'load_s':>8} {'analyze_s':>10}")
    for k in factors:
        data = replicate(base, k)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "scale.sqlite3"
            t0 = time.perf_counter()
            import_store(data, db)
            t1 = time.perf_counter()
            store = load(db)
            t2 = time.perf_counter()
            analyze(store, TODAY, now_hour=9)
            t3 = time.perf_counter()
        print(f"{50 * k:>7} {t1 - t0:>9.2f} {t2 - t1:>8.2f} {t3 - t2:>10.2f}", flush=True)


if __name__ == "__main__":
    main([int(x) for x in sys.argv[1:]] or [1, 10])
