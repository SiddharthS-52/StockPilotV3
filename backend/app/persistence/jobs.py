"""Background jobs on PostgreSQL (plan step 2.7, decision D8): no Redis, no always-on worker.

* **Enqueue** from the API (app role) or from another job. `dedupe_key` makes "ask twice" mean one job while
  the first is still pending or running.
* **Claim** with FOR UPDATE SKIP LOCKED, so concurrent workers never take the same job. A claim stamps a fresh
  *lease*; only the holder may finish the job. A worker that dies leaves a `running` job whose claim expires
  after the visibility timeout; the next worker takes it over (counted as an attempt, noted as lost).
* **Run** each job in a transaction scoped to ITS tenant, so row-level security applies to what the handler
  reads and writes, and a failing handler's writes roll back with it. If the lease was lost meanwhile, the
  handler's writes roll back too: a slow worker cannot double-apply work another worker took over.
* **Retry** with exponential backoff up to `max_attempts`, then **dead-letter**: status `dead`, the reason kept,
  visible through the API, and sendable back to the queue by a person (`app_retry_job`). A `PermanentError`
  (the work can never succeed, e.g. its input is gone) goes straight to `dead`.
* Every attempt is appended to `attempt_log`, so what happened is visible after the fact.
Only the database clock is used.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import psycopg
from psycopg.types.json import Jsonb

from ..observability import context as obs
from ..observability import report_exception
from ..observability.logs import event, get_logger
from .db import tenant_tx

MAX_ERROR_CHARS = 2000
log = get_logger("jobs")


class PermanentError(Exception):
    """Raised by a handler when retrying cannot help; the job is dead-lettered at once."""


class _LeaseLost(Exception):
    pass


@dataclass(frozen=True)
class JobContext:
    job_id: int
    tenant_id: str
    store_id: str | None
    kind: str
    payload: dict
    attempt: int
    max_attempts: int
    created_by: str | None
    services: Mapping[str, Any] = field(default_factory=dict)


Handler = Callable[[psycopg.Connection, JobContext], "dict | None"]


@dataclass
class BatchStats:
    claimed: int = 0
    done: int = 0
    retried: int = 0
    dead: int = 0
    lost: int = 0           # the lease was taken over while the handler ran; its writes were rolled back

    def add(self, other: "BatchStats") -> None:
        for name in ("claimed", "done", "retried", "dead", "lost"):
            setattr(self, name, getattr(self, name) + getattr(other, name))


@dataclass(frozen=True)
class Enqueued:
    job_id: int
    created: bool           # False: an identical pending/running job (same dedupe_key) already existed


# ---------------------------------------------------------------- enqueue

def enqueue(conn, tenant_id, kind: str, payload: dict | None = None, *, user_id=None, store_id=None, delay_seconds: float = 0,
            max_attempts: int = 5, dedupe_key: str | None = None) -> Enqueued:
    with tenant_tx(conn, tenant_id, user_id):
        for _ in range(2):                                    # the second pass covers "the duplicate finished just now"
            row = conn.execute(
                "INSERT INTO jobs (tenant_id, store_id, kind, payload, run_after, max_attempts, dedupe_key, created_by, request_id) "
                "VALUES (%s,%s,%s,%s, now() + make_interval(secs => %s), %s,%s,%s,%s) "
                "ON CONFLICT (tenant_id, kind, dedupe_key) WHERE dedupe_key IS NOT NULL AND status IN ('queued', 'running') DO NOTHING RETURNING id",
                (str(tenant_id), store_id, kind, Jsonb(payload or {}), delay_seconds, max_attempts, dedupe_key,
                 str(user_id) if user_id else None, obs.current().get("request_id"))).fetchone()
            if row:
                event(log, logging.INFO, "job queued", job_id=row["id"], job_kind=kind, queued_for_tenant=str(tenant_id))
                return Enqueued(row["id"], True)
            existing = conn.execute("SELECT id FROM jobs WHERE tenant_id = %s AND kind = %s AND dedupe_key = %s AND status IN ('queued', 'running')",
                                    (str(tenant_id), kind, dedupe_key)).fetchone()
            if existing:
                return Enqueued(existing["id"], False)
    raise RuntimeError("could not enqueue the job")           # pragma: no cover - needs a pathological race twice in a row


# ---------------------------------------------------------------- claim

CLAIM_SQL = """
WITH picked AS (
  SELECT id, status AS was FROM jobs
   WHERE kind = ANY(%(kinds)s)
     AND ((status = 'queued' AND run_after <= now())
       OR (status = 'running' AND locked_at < now() - make_interval(secs => %(visibility)s)))
   ORDER BY run_after, id
   FOR UPDATE SKIP LOCKED
   LIMIT %(limit)s
)
UPDATE jobs j
   SET status = 'running', locked_at = now(), started_at = now(), lease = gen_random_uuid(), attempts = j.attempts + 1, finished_at = NULL
  FROM picked
 WHERE j.id = picked.id
RETURNING j.id, j.tenant_id, j.store_id, j.kind, j.payload, j.attempts, j.max_attempts, j.lease, j.created_by, j.request_id, picked.was
"""


def _entry(attempt: int, outcome: str, error: str | None = None) -> Jsonb:
    return Jsonb([{"attempt": attempt, "outcome": outcome, "error": error}])


def backoff_seconds(attempts: int, base: float, cap: float) -> float:
    """Wait before the next try: base, 2x base, 4x base ... never more than `cap`."""
    return min(base * (2 ** max(0, attempts - 1)), cap)


# ---------------------------------------------------------------- run

def run_batch(conn, handlers: Mapping[str, Handler], *, services: Mapping[str, Any] | None = None, limit: int = 5, visibility_seconds: float = 300,
              backoff_base_seconds: float = 30, backoff_cap_seconds: float = 3600) -> BatchStats:
    """Claim up to `limit` jobs this worker has handlers for, and run them. `conn` is a worker-role connection."""
    stats = BatchStats()
    if not handlers:
        return stats
    with conn.transaction():
        claimed = conn.execute(CLAIM_SQL, {"kinds": list(handlers), "limit": limit, "visibility": visibility_seconds}).fetchall()
    stats.claimed = len(claimed)
    for job in claimed:
        token = obs.start(job_id=job["id"], job_kind=job["kind"], tenant_id=str(job["tenant_id"]), origin_request_id=job["request_id"])
        try:
            _process(conn, job, handlers, services or {}, stats, visibility_seconds, backoff_base_seconds, backoff_cap_seconds)
        finally:
            obs.reset(token)
    return stats


def _process(conn, job, handlers, services, stats: BatchStats, visibility_seconds, backoff_base_seconds, backoff_cap_seconds) -> None:
    """One claimed job, with every outcome logged under its tenant, job id and (when it has one) the request that queued it."""
    started = time.perf_counter()
    seconds = lambda: round((time.perf_counter() - started) * 1000, 1)
    if job["was"] == "running":                               # the previous holder never reported back
        error = f"the worker running attempt {job['attempts'] - 1} did not finish in {visibility_seconds:g}s"
        _settle(conn, job, previous_attempt=True, error=error)
        event(log, logging.WARNING, "job attempt lost", attempt=job["attempts"] - 1, reason=error)
    if job["attempts"] > job["max_attempts"]:
        _settle(conn, job, dead=True, error="gave up: every attempt was lost without a result")
        stats.dead += 1
        event(log, logging.ERROR, "job dead-lettered", attempt=job["attempts"], reason="every attempt was lost without a result")
        return
    ctx = JobContext(job["id"], str(job["tenant_id"]), str(job["store_id"]) if job["store_id"] else None, job["kind"], job["payload"],
                     job["attempts"], job["max_attempts"], str(job["created_by"]) if job["created_by"] else None, services)
    try:
        with tenant_tx(conn, ctx.tenant_id, ctx.created_by):
            result = handlers[job["kind"]](conn, ctx)
            done = conn.execute(
                "UPDATE jobs SET status = 'done', result = %s, locked_at = NULL, lease = NULL, finished_at = now(), last_error = NULL, "
                "attempt_log = attempt_log || %s WHERE id = %s AND lease = %s",
                (Jsonb(result or {}), _entry(job["attempts"], "done"), job["id"], job["lease"])).rowcount
            if done != 1:
                raise _LeaseLost()
        stats.done += 1
        event(log, logging.INFO, "job done", attempt=job["attempts"], duration_ms=seconds())
    except _LeaseLost:
        stats.lost += 1
        event(log, logging.WARNING, "job lease lost: another worker took it over, this attempt's work was rolled back", attempt=job["attempts"], duration_ms=seconds())
    except Exception as exc:                                  # the handler's transaction is rolled back
        error = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS]
        final = isinstance(exc, PermanentError) or job["attempts"] >= job["max_attempts"]
        delay = 0 if final else backoff_seconds(job["attempts"], backoff_base_seconds, backoff_cap_seconds)
        applied = _settle(conn, job, dead=final, error=error, delay=delay)
        if not applied:
            stats.lost += 1
            event(log, logging.WARNING, "job failed after its lease was lost", attempt=job["attempts"], duration_ms=seconds())
        elif final:
            stats.dead += 1
            event(log, logging.ERROR, "job dead-lettered", exc_info=(type(exc), exc, exc.__traceback__), attempt=job["attempts"], duration_ms=seconds(),
                  permanent=isinstance(exc, PermanentError))
            report_exception(exc, attempt=job["attempts"])
        else:
            stats.retried += 1
            event(log, logging.WARNING, "job failed, will retry", attempt=job["attempts"], retry_in_seconds=delay, duration_ms=seconds(), reason=error)


def _settle(conn, job, *, dead: bool = False, error: str | None = None, delay: float = 0, previous_attempt: bool = False) -> bool:
    """Record a failed (or lost) attempt. Only the lease holder may; returns False if someone else holds the job now."""
    with conn.transaction():
        if previous_attempt:                                  # note the lost attempt; the job stays claimed by this worker
            return conn.execute("UPDATE jobs SET attempt_log = attempt_log || %s, last_error = %s WHERE id = %s AND lease = %s",
                                (_entry(job["attempts"] - 1, "lost", error), error, job["id"], job["lease"])).rowcount == 1
        return conn.execute(
            "UPDATE jobs SET status = %s, last_error = %s, locked_at = NULL, lease = NULL, attempt_log = attempt_log || %s, "
            "finished_at = CASE WHEN %s THEN now() END, run_after = CASE WHEN %s THEN run_after ELSE now() + make_interval(secs => %s) END "
            "WHERE id = %s AND lease = %s",
            ("dead" if dead else "queued", error, _entry(job["attempts"], "dead" if dead else "error", error), dead, dead, delay, job["id"], job["lease"])).rowcount == 1


def drain(conn, handlers: Mapping[str, Handler], *, budget_seconds: float = 20, **kw) -> BatchStats:
    """Keep running batches until there is nothing ready, or the time budget (a serverless function's) is nearly used."""
    total, started = BatchStats(), time.monotonic()
    while True:
        stats = run_batch(conn, handlers, **kw)
        total.add(stats)
        if stats.claimed == 0 or time.monotonic() - started >= budget_seconds:
            return total
