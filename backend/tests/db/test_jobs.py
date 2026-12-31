"""Step 2.7: background jobs run once, retry with backoff, dead-letter visibly, and can be sent back by a person."""
from __future__ import annotations

import threading
import uuid

import psycopg
import pytest

from app.persistence import provision
from app.persistence.db import connect, tenant_tx
from app.persistence.jobs import PermanentError, backoff_seconds, drain, enqueue, run_batch

APP, WORKER = provision.APP, provision.WORKER
FAST = dict(backoff_base_seconds=0, backoff_cap_seconds=0)             # retry immediately; the real backoff is tested separately


class Org:
    def __init__(self, urls, products=1):
        self.urls = urls
        with connect(urls[APP]) as c:
            self.user = str(c.execute("SELECT app_provision_user(%s, %s, 'J') AS id", (f"sub-{uuid.uuid4().hex}", f"{uuid.uuid4().hex[:8]}@x.test")).fetchone()["id"])
            self.tenant = str(c.execute("SELECT app_create_tenant(%s, 'Jobs org', 'Jobs store', 'America/Toronto', 'CAD') AS id", (self.user,)).fetchone()["id"])
            with tenant_tx(c, self.tenant, self.user):
                self.store = str(c.execute("SELECT id FROM stores").fetchone()["id"])
                for n in range(products):
                    c.execute("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%s,%s,%s,'x','Dry',5)", (self.tenant, self.store, f"P{n}"))
        self.kind = f"t.{uuid.uuid4().hex[:10]}"                                   # the database is shared with other tests: only run MY jobs
        self.app = connect(urls[APP])
        self.worker = connect(urls[WORKER])

    def enqueue(self, kind=None, payload=None, **kw):
        return enqueue(self.app, self.tenant, kind or self.kind, payload, user_id=self.user, **kw)

    def job(self, job_id):
        with psycopg.connect(self.urls["admin"], row_factory=psycopg.rows.dict_row) as c:
            return c.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()

    def sql(self, query, *params):
        with psycopg.connect(self.urls["admin"], autocommit=True, row_factory=psycopg.rows.dict_row) as c:
            cur = c.execute(query, params)
            return cur.fetchall() if cur.description else []

    def run(self, handlers, **kw):
        return run_batch(self.worker, handlers, **{**FAST, **kw})

    def h(self, fn):
        return {self.kind: fn}

    def close(self):
        self.app.close(); self.worker.close()


@pytest.fixture
def org(database):
    o = Org(database)
    yield o
    o.close()


# ---------------------------------------------------------------- the happy path

def test_a_job_runs_in_its_own_tenants_context_and_records_the_result(database, org):
    other = Org(database, products=5)
    seen = []

    def handler(conn, ctx):
        seen.append(ctx)
        return {"products": conn.execute("SELECT count(*) AS n FROM products").fetchone()["n"], "payload": ctx.payload}

    job = org.enqueue(payload={"n": 1}, store_id=org.store)
    other.enqueue()                                                                     # another tenant's job is waiting too
    stats = org.run({org.kind: handler, other.kind: handler})
    assert (stats.claimed, stats.done) == (2, 2)                                        # a worker serves every tenant ...
    row = org.job(job.job_id)
    assert row["status"] == "done" and row["result"] == {"products": 1, "payload": {"n": 1}} and row["lease"] is None and row["finished_at"] is not None
    assert [e["outcome"] for e in row["attempt_log"]] == ["done"] and row["attempts"] == 1
    assert {c.tenant_id: c.attempt for c in seen} == {org.tenant: 1, other.tenant: 1}
    assert next(c for c in seen if c.tenant_id == other.tenant).store_id is None
    other.close()


def test_the_handler_sees_only_its_own_tenants_rows_whatever_it_asks_for(database, org):
    other = Org(database, products=3)
    results = {}

    def handler(conn, ctx):
        results[ctx.tenant_id] = conn.execute("SELECT count(*) AS n FROM products").fetchone()["n"]
        return {}

    org.enqueue(); other.enqueue()
    org.run({org.kind: handler, other.kind: handler})
    assert results == {org.tenant: 1, other.tenant: 3}
    other.close()


def test_only_kinds_the_worker_has_handlers_for_are_taken(org):
    job = org.enqueue(kind="t.unknown")
    assert org.run(org.h(lambda c, x: {})).claimed == 0 and org.job(job.job_id)["status"] == "queued"
    assert org.run({}).claimed == 0


def test_a_job_scheduled_for_later_waits(org):
    job = org.enqueue(delay_seconds=3600)
    assert org.run(org.h(lambda c, x: {})).claimed == 0 and org.job(job.job_id)["status"] == "queued"


# ---------------------------------------------------------------- failure, retry, dead letter

def test_a_failing_job_is_retried_then_dead_lettered_with_the_reason_and_its_writes_rolled_back(org):
    def handler(conn, ctx):
        conn.execute("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%s,%s,%s,'x','Dry',5)", (ctx.tenant_id, org.store, f"W{ctx.attempt}"))
        raise ValueError(f"boom {ctx.attempt}")

    job = org.enqueue(max_attempts=3)
    outcomes = [org.run(org.h(handler)) for _ in range(4)]
    assert [(s.claimed, s.retried, s.dead) for s in outcomes] == [(1, 1, 0), (1, 1, 0), (1, 0, 1), (0, 0, 0)]
    row = org.job(job.job_id)
    assert row["status"] == "dead" and row["attempts"] == 3 and row["last_error"] == "ValueError: boom 3" and row["finished_at"] is not None and row["lease"] is None
    assert [(e["attempt"], e["outcome"], e["error"]) for e in row["attempt_log"]] == [(1, "error", "ValueError: boom 1"), (2, "error", "ValueError: boom 2"), (3, "dead", "ValueError: boom 3")]
    assert org.sql("SELECT count(*) AS n FROM products WHERE store_id = %s", org.store)[0]["n"] == 1        # nothing from the failed attempts stayed


def test_retries_wait_with_exponential_backoff(org):
    job = org.enqueue(max_attempts=5)
    failing = org.h(lambda c, x: 1 / 0)
    assert org.run(failing, backoff_base_seconds=100, backoff_cap_seconds=1000).retried == 1
    first = org.job(job.job_id)
    assert first["status"] == "queued" and org.run(failing).claimed == 0                  # not due yet
    waits = org.sql("SELECT extract(epoch FROM run_after - now()) AS s FROM jobs WHERE id = %s", job.job_id)[0]["s"]
    assert 90 < waits <= 100
    org.sql("UPDATE jobs SET run_after = now() WHERE id = %s", job.job_id)
    org.run(failing, backoff_base_seconds=100, backoff_cap_seconds=1000)
    assert 190 < org.sql("SELECT extract(epoch FROM run_after - now()) AS s FROM jobs WHERE id = %s", job.job_id)[0]["s"] <= 200


def test_backoff_doubles_and_is_capped():
    assert [backoff_seconds(n, 30, 3600) for n in (1, 2, 3, 4, 8, 20)] == [30, 60, 120, 240, 3600, 3600]
    assert backoff_seconds(1, 0, 0) == 0


def test_a_permanent_error_skips_the_retries(org):
    def handler(conn, ctx):
        raise PermanentError("the input file is gone")

    job = org.enqueue(max_attempts=5)
    stats = org.run(org.h(handler))
    row = org.job(job.job_id)
    assert (stats.dead, stats.retried) == (1, 0) and row["status"] == "dead" and row["attempts"] == 1 and row["last_error"] == "PermanentError: the input file is gone"


def test_a_long_error_message_is_cut_not_refused(org):
    job = org.enqueue(max_attempts=1)
    org.run(org.h(lambda c, x: (_ for _ in ()).throw(RuntimeError("x" * 100_000))))
    assert len(org.job(job.job_id)["last_error"]) == 2000


def test_a_person_can_send_only_a_dead_job_back_and_it_runs_again(org):
    job = org.enqueue(max_attempts=1)
    org.run(org.h(lambda c, x: 1 / 0))
    with tenant_tx(org.app, org.tenant, org.user):
        assert org.app.execute("SELECT app_retry_job(%s) AS r", (job.job_id,)).fetchone()["r"] == "retried"
        assert org.app.execute("SELECT app_retry_job(%s) AS r", (job.job_id,)).fetchone()["r"] == "not_dead"          # already queued
        assert org.app.execute("SELECT app_retry_job(%s) AS r", (10**12,)).fetchone()["r"] == "not_found"
    row = org.job(job.job_id)
    assert (row["status"], row["attempts"], row["retry_count"], row["finished_at"]) == ("queued", 0, 1, None)
    assert org.run(org.h(lambda c, x: {"ok": True})).done == 1
    assert org.job(job.job_id)["status"] == "done" and len(org.job(job.job_id)["attempt_log"]) == 2                    # history is kept across the retry


def test_another_tenant_cannot_retry_my_job_and_the_app_cannot_edit_jobs_directly(database, org):
    other = Org(database)
    job = org.enqueue(max_attempts=1)
    org.run(org.h(lambda c, x: 1 / 0))
    with tenant_tx(other.app, other.tenant, other.user):
        assert other.app.execute("SELECT app_retry_job(%s) AS r", (job.job_id,)).fetchone()["r"] == "not_found"
    assert org.job(job.job_id)["status"] == "dead"
    with tenant_tx(org.app, org.tenant, org.user):
        for statement in ("UPDATE jobs SET status = 'done'", "DELETE FROM jobs"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), org.app.transaction():
                org.app.execute(statement)
    other.close()


def test_a_dead_job_cannot_come_back_beside_an_identical_pending_one(org):
    first = org.enqueue(dedupe_key="same", max_attempts=1)
    org.run(org.h(lambda c, x: 1 / 0))
    assert org.job(first.job_id)["status"] == "dead"
    second = org.enqueue(dedupe_key="same")
    assert second.created and second.job_id != first.job_id
    with tenant_tx(org.app, org.tenant, org.user):
        assert org.app.execute("SELECT app_retry_job(%s) AS r", (first.job_id,)).fetchone()["r"] == "duplicate"
    assert org.job(first.job_id)["status"] == "dead"


# ---------------------------------------------------------------- once and only once

def test_asking_twice_while_pending_gives_one_job_but_not_after_it_finished(org):
    a, b = org.enqueue(dedupe_key="digest-2026-10-23"), org.enqueue(dedupe_key="digest-2026-10-23")
    assert (a.created, b.created, a.job_id) == (True, False, b.job_id)
    assert org.enqueue(dedupe_key="digest-2026-10-24").created and org.enqueue(kind="t.other", dedupe_key="digest-2026-10-23").created
    org.run(org.h(lambda c, x: {}))
    assert org.enqueue(dedupe_key="digest-2026-10-23").created                            # the earlier one is done
    assert org.enqueue().created and org.enqueue().created                                # no key: always a new job


def test_the_same_key_is_separate_for_each_tenant(database, org):
    other = Org(database)
    assert org.enqueue(dedupe_key="k").created and other.enqueue(dedupe_key="k").created
    other.close()


def test_concurrent_workers_run_each_job_exactly_once(database, org):
    ids = [org.enqueue(payload={"n": n}).job_id for n in range(30)]
    ran, lock, errors = [], threading.Lock(), []

    def handler(conn, ctx):
        with lock:
            ran.append(ctx.job_id)
        return {}

    def worker():
        try:
            with connect(database[WORKER]) as conn:
                drain(conn, org.h(handler), limit=3, **FAST)
        except Exception as exc:                                                         # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and sorted(ran) == sorted(ids)
    assert {org.job(i)["status"] for i in ids} == {"done"} and {org.job(i)["attempts"] for i in ids} == {1}


def test_a_worker_that_died_is_taken_over_after_the_visibility_timeout(org):
    job = org.enqueue()
    org.sql("UPDATE jobs SET status = 'running', attempts = 1, locked_at = now() - interval '10 minutes', started_at = now() - interval '10 minutes', "
            "lease = gen_random_uuid() WHERE id = %s", job.job_id)
    assert org.run(org.h(lambda c, x: {}), visibility_seconds=3600).claimed == 0               # still within its time
    stats = org.run(org.h(lambda c, x: {"ok": 1}), visibility_seconds=300)
    row = org.job(job.job_id)
    assert (stats.claimed, stats.done) == (1, 1) and row["attempts"] == 2
    assert [(e["attempt"], e["outcome"]) for e in row["attempt_log"]] == [(1, "lost"), (2, "done")]


def test_a_job_whose_every_attempt_was_lost_is_dead_lettered_without_running_again(org):
    job = org.enqueue(max_attempts=2)
    org.sql("UPDATE jobs SET status = 'running', attempts = 2, locked_at = now() - interval '1 hour', lease = gen_random_uuid() WHERE id = %s", job.job_id)
    ran = []
    stats = org.run(org.h(lambda c, x: ran.append(1)), visibility_seconds=60)
    row = org.job(job.job_id)
    assert stats.dead == 1 and not ran and row["status"] == "dead" and "gave up" in row["last_error"]


def test_a_slow_worker_whose_job_was_taken_over_cannot_apply_its_work(org):
    job = org.enqueue()

    def slow(conn, ctx):
        conn.execute("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%s,%s,'LATE','x','Dry',5)", (ctx.tenant_id, org.store))
        org.sql("UPDATE jobs SET lease = gen_random_uuid() WHERE id = %s", ctx.job_id)               # someone else took the job over meanwhile
        return {"mine": True}

    stats = org.run(org.h(slow))
    row = org.job(job.job_id)
    assert (stats.lost, stats.done) == (1, 0) and row["status"] == "running" and row["result"] is None
    assert org.sql("SELECT count(*) AS n FROM products WHERE sku = 'LATE'")[0]["n"] == 0            # its write was rolled back with the lost lease


def test_a_failing_slow_worker_does_not_overwrite_the_new_holder(org):
    job = org.enqueue()

    def slow_and_failing(conn, ctx):
        org.sql("UPDATE jobs SET lease = gen_random_uuid() WHERE id = %s", ctx.job_id)
        raise RuntimeError("too late to matter")

    stats = org.run(org.h(slow_and_failing))
    row = org.job(job.job_id)
    assert stats.lost == 1 and stats.retried == 0 and row["status"] == "running" and row["last_error"] is None


def test_draining_stops_when_nothing_is_ready_or_the_time_budget_is_spent(org):
    for _ in range(7):
        org.enqueue()
    assert drain(org.worker, org.h(lambda c, x: {}), limit=2, **FAST).done == 7
    for _ in range(7):
        org.enqueue()
    assert drain(org.worker, org.h(lambda c, x: {}), limit=2, budget_seconds=0, **FAST).done == 2     # one batch, then the budget is gone


def test_the_database_refuses_a_job_in_an_impossible_state(org):
    job = org.enqueue()
    for change in ("status = 'running'", "status = 'done'", "status = 'queued', lease = gen_random_uuid()", "kind = ' '", "max_attempts = 0"):
        with pytest.raises(psycopg.errors.CheckViolation):
            org.sql(f"UPDATE jobs SET {change} WHERE id = %s", job.job_id)


def test_a_worker_never_waits_for_a_job_another_worker_is_claiming(database, org):
    """SKIP LOCKED: while one claim is still open, a second worker takes a different job instead of blocking on the first."""
    from app.persistence.jobs import CLAIM_SQL
    first, second = org.enqueue(), org.enqueue()
    with connect(database[WORKER]) as holder, connect(database[WORKER]) as other:
        with holder.transaction():
            held = holder.execute(CLAIM_SQL, {"kinds": [org.kind], "limit": 1, "visibility": 300}).fetchall()      # claimed, not yet committed
            other.execute("SET lock_timeout = '2s'")
            stats = run_batch(other, org.h(lambda c, x: {}), limit=1, **FAST)
            assert [j["id"] for j in held] == [first.job_id] and stats.claimed == 1 and org.job(second.job_id)["status"] == "done"
