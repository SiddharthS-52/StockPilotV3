"""Running the engine on what is in PostgreSQL and keeping the result as an immutable snapshot (plan step 3.1).

`run_analysis` loads the store, asks the engine (through `services.analysis`), and saves the run, its tables and its recommendations in ONE
transaction. The same inputs give the same run: a second request with nothing changed returns the existing snapshot. Reads serve
stored snapshots only; nothing here recomputes on a read.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable

import psycopg
from psycopg.types.json import Jsonb

from ..domain.store_clock import StoreClock
from ..observability.logs import event, get_logger
from ..services.analysis import ENGINE_VERSION, TABLES, Analysis, analyze_store
from .db import tenant_tx
from .engine_loader import load_engine_store

log = get_logger("analysis")
LATEST = "latest"


class AnalysisError(Exception):
    """The analysis cannot be run as asked (nothing was saved)."""


@dataclass(frozen=True)
class AnalysisContext:
    tenant_id: str
    store_id: str
    user_id: str | None
    request_id: str | None = None


@dataclass(frozen=True)
class RunResult:
    run_id: str
    created: bool                 # False: the same inputs had already been analysed; this is that run
    as_of: date
    sku_count: int


def _moment(conn, ctx, as_of: date | None, now_fn):
    store = conn.execute("SELECT timezone, day_starts_at FROM stores WHERE id = %s", (ctx.store_id,)).fetchone()
    clock = StoreClock.from_config({"timezone": store["timezone"], "day_starts_at": store["day_starts_at"].strftime("%H:%M")}, now_fn)
    now = clock.moment()
    if as_of is None or as_of == now.day:
        return now.day, now.hour, now.minute
    if as_of > now.day:
        raise AnalysisError(f"{as_of} is in the future (the store's date is {now.day})")
    return as_of, 23, 59                                   # a past day is analysed as it stood at the end of that day


def run_analysis(conn: psycopg.Connection, ctx: AnalysisContext, *, as_of: date | None = None,
                 now_fn: Callable[[], datetime] | None = None) -> RunResult:
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        day, hour, minute = _moment(conn, ctx, as_of, now_fn)
    store = load_engine_store(conn, ctx.tenant_id, ctx.store_id, ctx.user_id)
    if store["baseline"].empty:
        raise AnalysisError("this store has no opening balance yet, so there is nothing to analyse")
    analysis = analyze_store(store, day, hour, minute)
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"analysis:{ctx.store_id}",))
        existing = conn.execute(
            "SELECT id FROM analysis_runs WHERE store_id = %s AND as_of = %s AND now_hour = %s AND now_minute = %s AND engine_version = %s "
            "AND input_fingerprint = %s", (ctx.store_id, day, hour, minute, ENGINE_VERSION, analysis.fingerprint)).fetchone()
        if existing:
            event(log, logging.INFO, "analysis reused", run_id=str(existing["id"]), as_of=day.isoformat())
            return RunResult(str(existing["id"]), False, day, analysis.sku_count)
        run_id = _save(conn, ctx, analysis)
    event(log, logging.INFO, "analysis complete", run_id=run_id, as_of=day.isoformat(), sku_count=analysis.sku_count, duration_ms=analysis.duration_ms,
          recommendations=len(analysis.recommendations))
    return RunResult(run_id, True, day, analysis.sku_count)


def _save(conn, ctx: AnalysisContext, analysis: Analysis) -> str:
    run_id = str(conn.execute(
        "INSERT INTO analysis_runs (tenant_id, store_id, as_of, now_hour, now_minute, engine_version, input_fingerprint, sku_count, duration_ms, "
        "summary, quality, created_by, request_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (ctx.tenant_id, ctx.store_id, analysis.as_of, analysis.now_hour, analysis.now_minute, ENGINE_VERSION, analysis.fingerprint, analysis.sku_count,
         analysis.duration_ms, Jsonb(analysis.summary), Jsonb(analysis.quality), ctx.user_id, ctx.request_id)).fetchone()["id"])
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO analysis_tables (tenant_id, store_id, run_id, name, columns, dtypes, rows, row_count) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        [(ctx.tenant_id, ctx.store_id, run_id, name, Jsonb(t["columns"]), Jsonb(t["dtypes"]), Jsonb(t["rows"]), len(t["rows"]))
                         for name, t in analysis.tables.items()])
        cur.executemany("INSERT INTO recommendations (tenant_id, store_id, run_id, kind, subject_key, sku, supplier_id, title, detail, priority, payload) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        [(ctx.tenant_id, ctx.store_id, run_id, r.kind, r.subject_key, r.sku, r.supplier_id, r.title, r.detail, r.priority, Jsonb(r.payload))
                         for r in analysis.recommendations])
    conn.execute("INSERT INTO audit_events (tenant_id, store_id, actor_user_id, action, entity_type, entity_id, after_json, request_id) "
                 "VALUES (%s,%s,%s,'analysis.run','analysis_run',%s,%s,%s)",
                 (ctx.tenant_id, ctx.store_id, ctx.user_id, run_id, Jsonb({"as_of": analysis.as_of.isoformat(), "skus": analysis.sku_count,
                                                                           "recommendations": len(analysis.recommendations)}), ctx.request_id))
    return run_id


# ---------------------------------------------------------------- reading stored snapshots

RUN_COLUMNS = "id, as_of, now_hour, now_minute, engine_version, input_fingerprint, sku_count, duration_ms, summary, quality, created_by, created_at"


def run_summary(row) -> dict:
    return {"id": str(row["id"]), "as_of": row["as_of"].isoformat(), "now_hour": row["now_hour"], "now_minute": row["now_minute"],
            "engine_version": row["engine_version"], "input_fingerprint": row["input_fingerprint"], "sku_count": row["sku_count"],
            "duration_ms": row["duration_ms"], "created_by": str(row["created_by"]) if row["created_by"] else None,
            "created_at": row["created_at"].isoformat()}


def current_run(conn, store_id: str, run_id: str | None = None):
    """The run with this id, or (for None / 'latest') the newest by the day it describes, then by when it was made."""
    if run_id and run_id != LATEST:
        return conn.execute(f"SELECT {RUN_COLUMNS} FROM analysis_runs WHERE store_id = %s AND id = %s", (store_id, run_id)).fetchone()
    return conn.execute(f"SELECT {RUN_COLUMNS} FROM analysis_runs WHERE store_id = %s ORDER BY as_of DESC, created_at DESC, id DESC LIMIT 1", (store_id,)).fetchone()


def read_table(conn, store_id: str, run_id: str, name: str) -> dict | None:
    if name not in TABLES:
        return None
    row = conn.execute("SELECT columns, dtypes, rows FROM analysis_tables WHERE store_id = %s AND run_id = %s AND name = %s", (store_id, run_id, name)).fetchone()
    return None if row is None else {"columns": row["columns"], "dtypes": row["dtypes"], "rows": row["rows"]}
