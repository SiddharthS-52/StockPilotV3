"""Proves the two riskiest assumptions: tenant isolation via RLS + SET LOCAL, and a
Postgres-backed job queue that is safe under concurrent invocations."""
from __future__ import annotations

import threading
import uuid

import psycopg
import pytest

from spike.db import connect, tenant_tx
from spike.jobs import HANDLERS, drain, enqueue


# ---------- tenant isolation ----------

def test_app_role_has_no_bypass_privileges(db):
    with connect(db["app"]) as conn:
        r = conn.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone()
    assert r == {"rolsuper": False, "rolbypassrls": False}


def test_each_tenant_sees_only_its_own_rows(db, tenants):
    with connect(db["app"]) as conn:
        with tenant_tx(conn, tenants["A"]):
            a = {r["sku"] for r in conn.execute("SELECT sku FROM items").fetchall()}
        with tenant_tx(conn, tenants["B"]):
            b = {r["sku"] for r in conn.execute("SELECT sku FROM items").fetchall()}
    assert a == {"MILK", "EGGS"}
    assert b == {"BREAD"}


def test_no_tenant_context_matches_nothing(db, tenants):
    with connect(db["app"]) as conn:
        assert conn.execute("SELECT count(*) AS n FROM items").fetchone()["n"] == 0


def test_cannot_write_rows_for_another_tenant(db, tenants):
    with connect(db["app"]) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with tenant_tx(conn, tenants["A"]):
                conn.execute("INSERT INTO items (tenant_id, sku, qty) VALUES (%s, 'X', 1)", (tenants["B"],))


def test_cannot_update_or_see_another_tenants_row_by_id(db, tenants):
    with connect(db["app"]) as conn:
        with tenant_tx(conn, tenants["A"]):
            n = conn.execute("UPDATE items SET qty = 0 WHERE sku = 'BREAD'").rowcount
    assert n == 0


def test_tenant_context_does_not_leak_after_transaction(db, tenants):
    """Simulates a pooled connection being reused by the next request."""
    with connect(db["app"]) as conn:
        with tenant_tx(conn, tenants["A"]):
            assert conn.execute("SELECT count(*) AS n FROM items").fetchone()["n"] == 2
        assert conn.execute("SELECT current_setting('app.tenant_id', true) AS t").fetchone()["t"] in (None, "")
        assert conn.execute("SELECT count(*) AS n FROM items").fetchone()["n"] == 0


def test_app_role_cannot_read_tenant_list(db, tenants):
    with connect(db["app"]) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM tenants")


def test_tenant_id_must_be_a_uuid(db):
    with connect(db["app"]) as conn:
        with pytest.raises(ValueError):
            with tenant_tx(conn, "x' OR '1'='1"):
                pass


# ---------- job queue ----------

def _job_rows(db, ids):
    from psycopg.rows import dict_row
    with psycopg.connect(db["admin"], autocommit=True, row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT id, status, attempts, result, last_error FROM jobs WHERE id = ANY(%s) ORDER BY id", (ids,)
        ).fetchall()


def test_job_runs_under_its_own_tenant_context(db, tenants):
    with connect(db["app"]) as app:
        ja = enqueue(app, tenants["A"], "count_items")
        jb = enqueue(app, tenants["B"], "count_items")
    with connect(db["worker"]) as worker:
        drain(worker, HANDLERS, limit=50)
    rows = {r["id"]: r for r in _job_rows(db, [ja, jb])}
    assert rows[ja]["result"] == {"items": 2, "qty": "14.500"}
    assert rows[jb]["result"] == {"items": 1, "qty": "7.000"}


def test_concurrent_workers_never_process_a_job_twice(db, tenants):
    processed: list[int] = []
    lock = threading.Lock()

    def handler(conn, tenant_id, payload):
        with lock:
            processed.append(payload["n"])
        return {"n": payload["n"]}

    with connect(db["app"]) as app:
        ids = []
        for n in range(30):
            with tenant_tx(app, tenants["A"]):
                from psycopg.types.json import Jsonb
                ids.append(app.execute(
                    "INSERT INTO jobs (tenant_id, kind, payload) VALUES (%s, 'tracked', %s) RETURNING id",
                    (tenants["A"], Jsonb({"n": n, "batch": tenants["A"]})),
                ).fetchone()["id"])

    def run_worker():
        with connect(db["worker"]) as conn:
            for _ in range(15):
                drain(conn, {"tracked": handler}, limit=3)

    threads = [threading.Thread(target=run_worker) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert sorted(processed) == list(range(30))          # every job ran exactly once
    assert all(r["status"] == "done" for r in _job_rows(db, ids))


def test_failing_job_retries_then_goes_to_dead_letter(db, tenants):
    def boom(conn, tenant_id, payload):
        raise RuntimeError("supplier API down")

    with connect(db["app"]) as app:
        job = enqueue(app, tenants["A"], "boom")
    with connect(db["worker"]) as worker:
        for _ in range(3):
            drain(worker, {"boom": boom}, limit=50, max_attempts=3)
            with psycopg.connect(db["admin"], autocommit=True) as admin:   # skip the backoff delay
                admin.execute("UPDATE jobs SET run_after = now() WHERE id = %s", (job,))
    row = _job_rows(db, [job])[0]
    assert row["status"] == "dead"
    assert row["attempts"] == 3
    assert "supplier API down" in row["last_error"]


def test_stale_running_job_is_reclaimed(db, tenants):
    with connect(db["app"]) as app:
        job = enqueue(app, tenants["A"], "count_items")
    with psycopg.connect(db["admin"], autocommit=True) as admin:   # simulate a crashed worker
        admin.execute("UPDATE jobs SET status='running', attempts=1, locked_at = now() - interval '1 hour' WHERE id=%s", (job,))
    with connect(db["worker"]) as worker:
        drain(worker, HANDLERS, limit=50, visibility_seconds=300)
    row = _job_rows(db, [job])[0]
    assert row["status"] == "done" and row["attempts"] == 2


def test_job_failure_rolls_back_handler_writes(db, tenants):
    def write_then_fail(conn, tenant_id, payload):
        conn.execute("INSERT INTO items (tenant_id, sku, qty) VALUES (%s, 'GHOST', 1)", (tenant_id,))
        raise RuntimeError("fail after write")

    with connect(db["app"]) as app:
        enqueue(app, tenants["A"], "ghost")
    with connect(db["worker"]) as worker:
        drain(worker, {"ghost": write_then_fail}, limit=50)
    with psycopg.connect(db["admin"], autocommit=True) as admin:
        assert admin.execute("SELECT count(*) FROM items WHERE sku='GHOST'").fetchone()[0] == 0
        admin.execute("DELETE FROM jobs WHERE kind='ghost'")
