"""Connections and the per-transaction tenant context (ADR 0007).

Designed for transaction-mode poolers: no prepared statements, and the tenant and user are set with
`set_config(..., is_local => true)`, so they live and die with one transaction and can never leak onto
a connection that is reused for another request.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg.rows import dict_row

from ..observability import context as _context


def connect(conninfo: str) -> psycopg.Connection:
    return psycopg.connect(conninfo, autocommit=True, prepare_threshold=None, row_factory=dict_row)


def _request_id() -> str:
    """The request (or, for a background job, the request that queued it) that this transaction is working for. The database's audit
    triggers copy it into every row-change event, so a change can be traced to the request that made it."""
    ctx = _context.current()
    return (ctx.get("request_id") or ctx.get("origin_request_id") or "")[:64]


def _uuid(value, what: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise ValueError(f"{what} must be a UUID") from None


@contextmanager
def tenant_tx(conn: psycopg.Connection, tenant_id, user_id=None) -> Iterator[psycopg.Connection]:
    """One transaction scoped to a single tenant (and optionally the acting user)."""
    tenant = _uuid(tenant_id, "tenant_id")
    user = _uuid(user_id, "user_id") if user_id is not None else ""
    with conn.transaction():
        conn.execute("SELECT set_config('app.tenant_id', %s, true), set_config('app.user_id', %s, true), set_config('app.request_id', %s, true)",
                     (tenant, user, _request_id()))
        yield conn


@contextmanager
def user_tx(conn: psycopg.Connection, user_id) -> Iterator[psycopg.Connection]:
    """A transaction that knows only WHO is asking (to list their memberships before a tenant is chosen)."""
    user = _uuid(user_id, "user_id")
    with conn.transaction():
        conn.execute("SELECT set_config('app.tenant_id', '', true), set_config('app.user_id', %s, true), set_config('app.request_id', %s, true)", (user, _request_id()))
        yield conn
