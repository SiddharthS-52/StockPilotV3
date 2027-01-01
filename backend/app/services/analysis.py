"""Running the engine and keeping its results as a snapshot (plan step 3.1). Pure: no database here (persistence does that).

A snapshot is the engine's tables exactly as computed, stored as `{"columns", "dtypes", "rows"}` so that reading them back gives the same
frames. A run is identified by WHAT it was computed from (a fingerprint of every input frame, plus the date and time of day it was asked
for and the engine version): asking again with nothing changed is the same run, not a new one.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from ..domain import engine
from ..domain.recommendations import Recommendation, recommendations_from_report

ENGINE_VERSION = "engine-2027.1"          # change when the engine's output for the same input may change
TABLES = ("skus", "categories", "silent", "order_lines", "lots", "markdowns", "margins", "counts", "issues")


def jsonable(value):
    """Numpy numbers and NaN made safe for JSON (NaN -> None), recursively."""
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, (np.generic,)):
        value = value.item()
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


def table_payload(frame: pd.DataFrame) -> dict:
    """A frame as JSON-safe columns, dtypes and rows, exact enough to rebuild the same frame."""
    columns = [str(c) for c in frame.columns]
    data = [[jsonable(v) for v in frame[c].tolist()] for c in frame.columns]
    rows = [list(row) for row in zip(*data)] if data else []
    return {"columns": columns, "dtypes": {c: str(t) for c, t in zip(columns, frame.dtypes)}, "rows": rows}


def frame_from_payload(payload: dict) -> pd.DataFrame:
    frame = pd.DataFrame(payload["rows"], columns=payload["columns"])
    for column, dtype in payload["dtypes"].items():
        if dtype != "object":
            frame[column] = frame[column].astype(dtype)
    return frame


def fingerprint(store: dict, as_of: date, now_hour: int, now_minute: int) -> str:
    """A hash of everything the engine reads, so the same inputs give the same run."""
    digest = hashlib.sha256(f"{ENGINE_VERSION}|{as_of.isoformat()}|{now_hour}|{now_minute}".encode())
    for name in sorted(k for k, v in store.items() if isinstance(v, pd.DataFrame)):
        frame = store[name]
        digest.update(f"|{name}:{list(frame.columns)}:{len(frame)}".encode())
        if len(frame):
            digest.update(pd.util.hash_pandas_object(frame.astype(str), index=False).to_numpy().tobytes())
    digest.update(json.dumps(store.get("meta", {}), sort_keys=True, default=str).encode())
    return digest.hexdigest()


@dataclass
class Analysis:
    as_of: date
    now_hour: int
    now_minute: int
    fingerprint: str
    tables: dict[str, dict]            # name -> table_payload
    summary: dict
    quality: dict
    recommendations: list[Recommendation]
    sku_count: int
    duration_ms: int


def analyze_store(store: dict, as_of: date, now_hour: int, now_minute: int = 0) -> Analysis:
    started = time.perf_counter()
    report = engine.analyze(store, as_of, now_hour, now_minute)
    return Analysis(as_of, now_hour, now_minute, fingerprint(store, as_of, now_hour, now_minute),
                    {name: table_payload(report[name]) for name in TABLES}, jsonable(report["summary"]), jsonable(report["quality"]),
                    recommendations_from_report(report), len(report["skus"]), round((time.perf_counter() - started) * 1000))
