"""Fixtures: a throw-away Postgres with the spike schema applied.

Uses SPIKE_ADMIN_URL if set (CI uses a Postgres service container); otherwise starts an
embedded Postgres via pixeltable-pgserver, and skips DB tests if neither is available.
"""
from __future__ import annotations

import os
import uuid

import psycopg
import pytest

from spike.setup import apply_schema, role_url

APP_PW = "app-test-pw"
WORKER_PW = "worker-test-pw"


@pytest.fixture(scope="session")
def admin_url(tmp_path_factory):
    url = os.environ.get("SPIKE_ADMIN_URL")
    if url:
        yield url
        return
    try:
        import pixeltable_pgserver
    except ImportError:
        pytest.skip("no SPIKE_ADMIN_URL and pixeltable-pgserver is not installed")
    server = pixeltable_pgserver.get_server(tmp_path_factory.mktemp("pg"), cleanup_mode="stop")
    yield server.get_uri()
    server.cleanup()


@pytest.fixture(scope="session")
def db(admin_url):
    apply_schema(admin_url, APP_PW, WORKER_PW)
    return {
        "admin": admin_url,
        "app": role_url(admin_url, "stockpilot_app", APP_PW),
        "worker": role_url(admin_url, "stockpilot_worker", WORKER_PW),
    }


@pytest.fixture
def tenants(db):
    """Two fresh tenants, each with its own items, created as admin."""
    ids = {}
    with psycopg.connect(db["admin"], autocommit=True) as conn:
        for name in ("A", "B"):
            tid = str(uuid.uuid4())
            conn.execute("INSERT INTO tenants (id, name) VALUES (%s, %s)", (tid, name))
            ids[name] = tid
        for name, rows in (("A", [("MILK", "10"), ("EGGS", "4.5")]), ("B", [("BREAD", "7")])):
            for sku, qty in rows:
                conn.execute("INSERT INTO items (tenant_id, sku, qty) VALUES (%s, %s, %s)", (ids[name], sku, qty))
    return ids
