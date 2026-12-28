"""FastAPI entrypoint for the Vercel spike (Vercel detects `app` in main.py).

The X-Tenant-Id header is a SPIKE SHORTCUT. In production the tenant comes from the
authenticated session, never from a client-supplied header (plan section 4.3).
"""
from __future__ import annotations

import hmac
import os
from decimal import Decimal

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from spike.db import connect, tenant_tx
from spike.engine_probe import run_engine_probe
from spike.jobs import HANDLERS, drain, enqueue

app = FastAPI(title="StockPilot V3 Vercel spike")


class ItemIn(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    qty: Decimal = Field(ge=0, max_digits=12, decimal_places=3)


def _tenant(x_tenant_id: str | None) -> str:
    if not x_tenant_id:
        raise HTTPException(401, "missing tenant")
    return x_tenant_id


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/probe/engine")
def probe_engine():
    return run_engine_probe()


@app.get("/probe/db")
def probe_db():
    with connect() as conn:
        row = conn.execute(
            "SELECT current_user AS who, version() AS version, "
            "(SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user) AS bypasses_rls"
        ).fetchone()
    return row


@app.post("/items")
def add_item(item: ItemIn, x_tenant_id: str | None = Header(default=None)):
    tenant = _tenant(x_tenant_id)
    with connect() as conn, tenant_tx(conn, tenant):
        conn.execute(
            "INSERT INTO items (tenant_id, sku, qty) VALUES (%s, %s, %s) "
            "ON CONFLICT (tenant_id, sku) DO UPDATE SET qty = EXCLUDED.qty",
            (tenant, item.sku, item.qty),
        )
    return {"ok": True}


@app.get("/items")
def list_items(x_tenant_id: str | None = Header(default=None)):
    tenant = _tenant(x_tenant_id)
    with connect() as conn, tenant_tx(conn, tenant):
        rows = conn.execute("SELECT sku, qty FROM items ORDER BY sku").fetchall()
    return [{"sku": r["sku"], "qty": str(r["qty"])} for r in rows]


@app.post("/jobs/enqueue")
def enqueue_job(x_tenant_id: str | None = Header(default=None)):
    tenant = _tenant(x_tenant_id)
    with connect() as conn:
        return {"job_id": enqueue(conn, tenant, "count_items")}


@app.api_route("/jobs/drain", methods=["GET", "POST"])
def drain_jobs(authorization: str | None = Header(default=None)):
    """Called by a Vercel cron/schedule (which sends `Authorization: Bearer $CRON_SECRET`)."""
    secret = os.environ.get("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(authorization or "", f"Bearer {secret}"):
        raise HTTPException(401, "unauthorized")
    with connect(os.environ["WORKER_DATABASE_URL"]) as conn:
        return drain(conn, HANDLERS, limit=int(os.environ.get("DRAIN_LIMIT", "5")))
