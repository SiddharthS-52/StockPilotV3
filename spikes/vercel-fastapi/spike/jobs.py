"""Postgres-backed job queue (decision D8): no Redis, no always-on worker.

A scheduled or queue-triggered function calls drain() to process a small batch.
Claiming uses FOR UPDATE SKIP LOCKED so concurrent invocations never take the same job.
"""
from __future__ import annotations

from typing import Callable

from psycopg.types.json import Jsonb

from .db import tenant_tx

Handler = Callable[[object, str, dict], dict]

CLAIM_SQL = """
WITH picked AS (
  SELECT id FROM jobs
  WHERE kind = ANY(%(kinds)s)
    AND ((status = 'queued' AND run_after <= now())
      OR (status = 'running' AND locked_at < now() - make_interval(secs => %(visibility)s)))
  ORDER BY id
  FOR UPDATE SKIP LOCKED
  LIMIT %(limit)s
)
UPDATE jobs j
   SET status = 'running', locked_at = now(), attempts = j.attempts + 1
  FROM picked
 WHERE j.id = picked.id
RETURNING j.id, j.tenant_id, j.kind, j.payload, j.attempts
"""


def enqueue(conn, tenant_id, kind: str, payload: dict | None = None) -> int:
    with tenant_tx(conn, tenant_id):
        row = conn.execute(
            "INSERT INTO jobs (tenant_id, kind, payload) VALUES (%s, %s, %s) RETURNING id",
            (str(tenant_id), kind, Jsonb(payload or {})),
        ).fetchone()
    return row["id"]


def drain(conn, handlers: dict[str, Handler], *, limit: int = 5,
          visibility_seconds: int = 300, max_attempts: int = 3) -> dict:
    """Claim up to `limit` jobs, run each under its own tenant context."""
    with conn.transaction():
        claimed = conn.execute(
            CLAIM_SQL, {"limit": limit, "visibility": visibility_seconds, "kinds": list(handlers)}
        ).fetchall()   # only kinds this worker can handle; other kinds stay queued

    stats = {"claimed": len(claimed), "done": 0, "retried": 0, "dead": 0}
    for job in claimed:
        handler = handlers.get(job["kind"])
        if handler is None or job["attempts"] > max_attempts:
            _finish(conn, job, "dead", "no handler or attempts exceeded", None)
            stats["dead"] += 1
            continue
        try:
            with tenant_tx(conn, job["tenant_id"]):
                result = handler(conn, str(job["tenant_id"]), job["payload"])
                conn.execute(
                    "UPDATE jobs SET status='done', result=%s, locked_at=NULL, last_error=NULL WHERE id=%s",
                    (Jsonb(result), job["id"]),
                )
            stats["done"] += 1
        except Exception as exc:  # handler's transaction has been rolled back
            final = job["attempts"] >= max_attempts
            _finish(conn, job, "dead" if final else "queued", f"{type(exc).__name__}: {exc}",
                    None if final else 2 ** job["attempts"])
            stats["dead" if final else "retried"] += 1
    return stats


def _finish(conn, job, status: str, error: str | None, backoff_seconds: int | None) -> None:
    with conn.transaction():
        conn.execute(
            """UPDATE jobs
                  SET status=%s, last_error=%s, locked_at=NULL,
                      run_after = now() + make_interval(secs => %s)
                WHERE id=%s""",
            (status, error, backoff_seconds or 0, job["id"]),
        )


def count_items(conn, tenant_id: str, payload: dict) -> dict:
    """Demo handler: runs under the job's tenant context, so RLS limits what it can see."""
    row = conn.execute("SELECT count(*) AS n, coalesce(sum(qty),0) AS qty FROM items").fetchone()
    return {"items": row["n"], "qty": str(row["qty"])}


HANDLERS: dict[str, Handler] = {"count_items": count_items}
