"""Connection and tenant-context helpers.

Designed for transaction-mode poolers (e.g. Supavisor/pgbouncer on serverless):
- prepared statements are disabled (prepare_threshold=None)
- tenant context is set with set_config(..., is_local => true), so it lives and
  dies with the transaction and can never leak onto a pooled connection.
"""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(
        url or os.environ["DATABASE_URL"],
        autocommit=True,          # explicit transactions via conn.transaction()
        prepare_threshold=None,   # required for transaction-mode poolers
        row_factory=dict_row,
    )


@contextmanager
def tenant_tx(conn: psycopg.Connection, tenant_id):
    """Run a block inside one transaction scoped to a single tenant."""
    tid = str(uuid.UUID(str(tenant_id)))  # rejects anything that is not a UUID
    with conn.transaction():
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tid,))
        yield conn
