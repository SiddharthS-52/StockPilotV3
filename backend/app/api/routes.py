"""Endpoints. Every route either declares ONE permission (`PermissionRequired`), requires only a signed-in
user (`Authenticated`), or is listed in PUBLIC_ROUTES. tests/api/test_permission_matrix.py checks all of them."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..domain.barcodes import resolve_scan
from ..domain.csv_upload import MAX_BYTES
from ..domain.permissions import Permission, PermissionDenied, Role
from ..domain.recommendations import KINDS as RECOMMENDATION_KINDS
from ..domain.sales_import import FULL_STORE_DECLARED, LISTED_ONLY
from ..persistence.audit import changed_keys
from ..persistence.db import connect, tenant_tx, user_tx
from ..persistence.analysis_store import (LATEST, RUN_COLUMNS, AnalysisContext, AnalysisError, current_run, read_table, run_analysis, run_summary)
from ..persistence.job_handlers import ANALYSIS_RUN as ANALYSIS_JOB
from ..persistence.jobs import drain, enqueue
from ..persistence.migrate import head_revision
from ..persistence.import_pipeline import RECEIPTS, SALES, IdempotencyConflict, ImportContext, run_import
from ..domain.workflow import State as WorkflowState
from ..persistence.storage import StorageError, safe_filename
from ..persistence.workflow_store import (PolicyBlocked, WorkflowContext, WorkflowError, create_from_recommendations, create_purchase_order, get_item, get_policy,
                                          list_items, set_policy, transition, update_draft)
from ..services.analysis import TABLES as ANALYSIS_TABLES
from .deps import (EMAIL, Authenticated, Identity, Principal, PermissionRequired, audit, get_conn, require_store)

router = APIRouter()
PUBLIC_ROUTES = {("GET", "/health"), ("GET", "/ready")}
SECRET_ROUTES = {("GET", "/internal/jobs/drain")}      # not for people: the platform scheduler authenticates with a shared secret


def as_text(value):
    return None if value is None else str(value)


# ---------------------------------------------------------------- public and identity

@router.get("/health")
def health():
    """Is the process up? Says nothing about its dependencies (see /ready)."""
    return {"ok": True}


@router.get("/ready")
def ready(request: Request):
    """Can this deployment do its job? The deploy pipeline's smoke test: the database answers, its schema is the one this code
    expects (no newer or older migrations), and file storage is configured. Booleans only: nothing about the setup is revealed."""
    checks = {"database": False, "schema_current": False, "storage": request.app.state.storage is not None}
    try:
        conn = connect(request.app.state.settings.database_url)
        try:
            conn.execute("SELECT 1")
            checks["database"] = True
            row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            checks["schema_current"] = bool(row) and row["version_num"] == head_revision()
        finally:
            conn.close()
    except psycopg.Error:
        pass
    return JSONResponse(checks, status_code=200 if all(checks.values()) else 503)


@router.get("/me")
def me(identity: Identity = Depends(Authenticated()), conn: psycopg.Connection = Depends(get_conn)):
    with user_tx(conn, identity.user_id):
        memberships = conn.execute("SELECT id, tenant_id, role FROM memberships ORDER BY created_at").fetchall()
    organisations = []
    for m in memberships:
        with tenant_tx(conn, m["tenant_id"], identity.user_id):
            name = conn.execute("SELECT name FROM tenants").fetchone()["name"]
        organisations.append({"tenant_id": str(m["tenant_id"]), "name": name, "role": m["role"]})
    return {"user_id": identity.user_id, "email": identity.claims.email, "email_verified": identity.claims.email_verified,
            "name": identity.claims.name, "organisations": organisations}


# ---------------------------------------------------------------- stores and inventory

@router.get("/stores")
def stores(principal: Principal = Depends(PermissionRequired(Permission.INVENTORY_READ)),
           conn: psycopg.Connection = Depends(get_conn)):
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        rows = conn.execute("SELECT id, name, timezone, currency FROM stores WHERE id = ANY(%s::uuid[]) ORDER BY name",
                            (list(principal.store_ids),)).fetchall()
    return [{"id": str(r["id"]), "name": r["name"], "timezone": r["timezone"], "currency": r["currency"].strip()} for r in rows]


@router.get("/inventory/balances")
def balances(limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0),
             principal: Principal = Depends(PermissionRequired(Permission.INVENTORY_READ)),
             conn: psycopg.Connection = Depends(get_conn)):
    """Stock on hand per product: the sum of the store's live ledger entries (reversals cancel what they reverse)."""
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        rows = conn.execute(
            "SELECT p.sku, p.item_name, p.category, COALESCE(sum(e.quantity_delta) FILTER (WHERE e.affects_stock), 0) AS on_hand "
            "FROM products p LEFT JOIN ledger_entries e ON e.tenant_id = p.tenant_id AND e.store_id = p.store_id AND e.sku = p.sku "
            "WHERE p.store_id = %s GROUP BY p.sku, p.item_name, p.category ORDER BY p.sku LIMIT %s OFFSET %s",
            (store, limit, offset)).fetchall()
    return [{"sku": r["sku"], "item_name": r["item_name"], "category": r["category"], "on_hand": format(r["on_hand"].normalize(), "f") if r["on_hand"] else "0"}
            for r in rows]


class ScanIn(BaseModel):
    value: str = Field(max_length=64)


@router.post("/scans/resolve")
def scans_resolve(body: ScanIn, principal: Principal = Depends(PermissionRequired(Permission.SCAN_RESOLVE)),
                  conn: psycopg.Connection = Depends(get_conn)):
    """A barcode or SKU, decoded in the browser, matched to a product (ADR 0005)."""
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        products = conn.execute("SELECT sku, barcode FROM products WHERE store_id = %s", (store,)).fetchall()
    return asdict(resolve_scan(body.value, products))


def _audit_item(r, detail: bool = False) -> dict:
    out = {"id": r["id"], "action": r["action"], "entity_type": r["entity_type"], "entity_id": r["entity_id"], "store_id": as_text(r["store_id"]),
           "actor_user_id": as_text(r["actor_user_id"]), "occurred_at": r["occurred_at"].isoformat(), "request_id": r["request_id"],
           "changes": changed_keys(r["before_json"], r["after_json"])}
    if detail:
        out["before"], out["after"] = r["before_json"], r["after_json"]
    return out


@router.get("/audit-events")
def audit_events(limit: int = Query(50, ge=1, le=500), before_id: int | None = Query(None, ge=1), request_id: str | None = Query(None, max_length=64),
                 entity_type: str | None = Query(None, max_length=64), entity_id: str | None = Query(None, max_length=200),
                 actor_user_id: uuid.UUID | None = Query(None), action: str | None = Query(None, max_length=64),
                 kind: str | None = Query(None, pattern="^(events|rows)$"), detail: bool = Query(False),
                 principal: Principal = Depends(PermissionRequired(Permission.AUDIT_READ)), conn: psycopg.Connection = Depends(get_conn)):
    """The audit trail, newest first. Two kinds of record: `events` say WHY something happened (workflow.approve, team.role_changed, import.posted);
    `rows` are the database's own record of WHAT changed (row.insert / row.update / row.delete with the row before and after). Filter by the
    request (the id is in every response's X-Request-Id and in the logs), the thing that changed, or who did it. `detail=true` adds before and after;
    `before_id` pages back from the last id you saw."""
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        rows = conn.execute(
            "SELECT * FROM audit_events WHERE (%s::bigint IS NULL OR id < %s) AND (%s::text IS NULL OR request_id = %s) AND (%s::text IS NULL OR entity_type = %s) "
            "AND (%s::text IS NULL OR entity_id = %s) AND (%s::uuid IS NULL OR actor_user_id = %s) AND (%s::text IS NULL OR action = %s) "
            "AND (%s::text IS NULL OR (%s = 'rows') = (action LIKE 'row.%%')) ORDER BY id DESC LIMIT %s",
            (before_id, before_id, request_id, request_id, entity_type, entity_type, entity_id, entity_id, actor_user_id, actor_user_id, action, action,
             kind, kind, limit)).fetchall()
    return [_audit_item(r, detail) for r in rows]


@router.get("/audit-events/{event_id}")
def audit_event(event_id: int, principal: Principal = Depends(PermissionRequired(Permission.AUDIT_READ)), conn: psycopg.Connection = Depends(get_conn)):
    """One audit event with the state before and after."""
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        row = conn.execute("SELECT * FROM audit_events WHERE id = %s", (event_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "no such audit event")
    return _audit_item(row, True)


# ---------------------------------------------------------------- team

@router.get("/team/members")
def team_members(principal: Principal = Depends(PermissionRequired(Permission.TEAM_READ)),
                 conn: psycopg.Connection = Depends(get_conn)):
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        rows = conn.execute(
            "SELECT m.id, m.role, u.display_name, u.email, "
            "COALESCE(array_agg(ms.store_id) FILTER (WHERE ms.store_id IS NOT NULL), '{}') AS stores "
            "FROM memberships m JOIN users u ON u.id = m.user_id LEFT JOIN membership_stores ms ON ms.membership_id = m.id "
            "GROUP BY m.id, m.role, u.display_name, u.email, m.created_at ORDER BY m.created_at").fetchall()
    return [{"membership_id": str(r["id"]), "role": r["role"], "name": r["display_name"], "email": r["email"],
             "store_ids": [str(s) for s in r["stores"]]} for r in rows]


class InviteIn(BaseModel):
    email: str = Field(max_length=254)
    role: Role
    store_ids: list[uuid.UUID] | None = None


@router.post("/team/invitations", status_code=201)
def invite(body: InviteIn, request: Request, principal: Principal = Depends(PermissionRequired(Permission.TEAM_MANAGE)),
           conn: psycopg.Connection = Depends(get_conn)):
    """Create an invitation. The token is shown ONCE; only its hash is stored."""
    email = body.email.strip().lower()
    if not EMAIL.match(email):
        raise HTTPException(422, "enter a valid email address")
    if body.role is Role.OWNER:
        raise HTTPException(422, "invite as manager or staff; promote to owner afterwards")
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=request.app.state.settings.invitation_ttl_days)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        stores = [str(r["id"]) for r in conn.execute("SELECT id FROM stores WHERE status = 'active'").fetchall()]
        chosen = [str(s) for s in body.store_ids] if body.store_ids else stores
        if not set(chosen) <= set(stores):
            raise HTTPException(422, "unknown store")
        try:
            with conn.transaction():
                invitation = conn.execute(
                    "INSERT INTO invitations (tenant_id, email, role, token_hash, expires_at, created_by) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                    (principal.tenant_id, email, body.role.value, hashlib.sha256(token.encode()).hexdigest(), expires, principal.user_id)).fetchone()["id"]
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "there is already a pending invitation for that email") from None
        for store in chosen:
            conn.execute("INSERT INTO invitation_stores VALUES (%s,%s,%s)", (principal.tenant_id, invitation, store))
        audit(conn, principal, "team.invited", "invitation", str(invitation), None, {"email": email, "role": body.role.value})
    return {"invitation_id": str(invitation), "token": token, "tenant_id": principal.tenant_id, "email": email,
            "role": body.role.value, "expires_at": expires.isoformat()}


class AcceptIn(BaseModel):
    tenant_id: uuid.UUID
    token: str = Field(min_length=20, max_length=200)


@router.post("/invitations/accept")
def accept_invitation(body: AcceptIn, request: Request, identity: Identity = Depends(Authenticated()),
                      conn: psycopg.Connection = Depends(get_conn)):
    """Join an organisation with an invitation token. Needs a signed-in user whose VERIFIED email matches."""
    claims = identity.claims
    if not (claims.email and claims.email_verified):
        raise HTTPException(403, "your email address must be verified before you can accept an invitation")
    token_hash = hashlib.sha256(body.token.encode()).hexdigest()
    with tenant_tx(conn, body.tenant_id, identity.user_id):
        invitation = conn.execute("SELECT id, email, role, expires_at FROM invitations WHERE token_hash = %s AND accepted_at IS NULL",
                                  (token_hash,)).fetchone()
        if invitation is None:
            raise HTTPException(404, "invitation not found or already used")
        if invitation["expires_at"] < datetime.now(timezone.utc):
            raise HTTPException(410, "this invitation has expired")
        if invitation["email"] != claims.email:
            raise HTTPException(403, "this invitation was sent to a different email address")
        try:
            with conn.transaction():
                member = conn.execute("INSERT INTO memberships (tenant_id, user_id, role) VALUES (%s,%s,%s) RETURNING id",
                                      (str(body.tenant_id), identity.user_id, invitation["role"])).fetchone()["id"]
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "you already belong to this organisation") from None
        conn.execute("INSERT INTO membership_stores SELECT tenant_id, %s, store_id FROM invitation_stores WHERE invitation_id = %s",
                     (member, invitation["id"]))
        conn.execute("UPDATE invitations SET accepted_by = %s, accepted_at = now() WHERE id = %s", (identity.user_id, invitation["id"]))
        principal = Principal(identity.user_id, claims.subject, claims.email, True, str(body.tenant_id), str(member),
                              Role(invitation["role"]), frozenset(), None, request.state.request_id)
        audit(conn, principal, "team.joined", "membership", str(member), None, {"role": invitation["role"]})
    return {"tenant_id": str(body.tenant_id), "role": invitation["role"]}


class RoleIn(BaseModel):
    role: Role


def _owner_count(conn) -> int:
    return len(conn.execute("SELECT id FROM memberships WHERE role = 'owner' FOR UPDATE").fetchall())


@router.patch("/team/members/{membership_id}")
def change_role(membership_id: uuid.UUID, body: RoleIn,
                principal: Principal = Depends(PermissionRequired(Permission.TEAM_MANAGE)),
                conn: psycopg.Connection = Depends(get_conn)):
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        owners = _owner_count(conn)
        member = conn.execute("SELECT id, role FROM memberships WHERE id = %s FOR UPDATE", (membership_id,)).fetchone()
        if member is None:
            raise HTTPException(404, "member not found")
        if member["role"] == "owner" and body.role is not Role.OWNER and owners <= 1:
            raise HTTPException(409, "an organisation must keep at least one owner")
        conn.execute("UPDATE memberships SET role = %s WHERE id = %s", (body.role.value, membership_id))
        audit(conn, principal, "team.role_changed", "membership", str(membership_id), {"role": member["role"]}, {"role": body.role.value})
    return {"membership_id": str(membership_id), "role": body.role.value}


@router.delete("/team/members/{membership_id}", status_code=204)
def remove_member(membership_id: uuid.UUID, principal: Principal = Depends(PermissionRequired(Permission.TEAM_MANAGE)),
                  conn: psycopg.Connection = Depends(get_conn)):
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        owners = _owner_count(conn)
        member = conn.execute("SELECT id, role FROM memberships WHERE id = %s FOR UPDATE", (membership_id,)).fetchone()
        if member is None:
            raise HTTPException(404, "member not found")
        if member["role"] == "owner" and owners <= 1:
            raise HTTPException(409, "an organisation must keep at least one owner")
        conn.execute("DELETE FROM membership_stores WHERE membership_id = %s", (membership_id,))
        conn.execute("DELETE FROM memberships WHERE id = %s", (membership_id,))
        audit(conn, principal, "team.removed", "membership", str(membership_id), {"role": member["role"]}, None)


# ---------------------------------------------------------------- daily file imports (plan step 2.5)

IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


async def read_upload(request: Request) -> bytes:
    """The raw request body, refused as soon as it passes the size limit (not after buffering all of it)."""
    declared = request.headers.get("Content-Length", "")
    if declared.isdigit() and int(declared) > MAX_BYTES:
        raise HTTPException(413, f"the file is larger than {MAX_BYTES // (1024 * 1024)} MB")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BYTES:
            raise HTTPException(413, f"the file is larger than {MAX_BYTES // (1024 * 1024)} MB")
        chunks.append(chunk)
    return b"".join(chunks)


def _import(kind: str, request: Request, principal: Principal, conn, data: bytes, mode: str, filename: str | None,
            idempotency_key: str | None):
    storage = request.app.state.storage
    if storage is None:
        raise HTTPException(503, "file storage is not configured")
    if idempotency_key is not None and not IDEMPOTENCY_KEY.match(idempotency_key):
        raise HTTPException(400, "Idempotency-Key must be 1-128 letters, digits or . _ : -")
    if mode not in (LISTED_ONLY, FULL_STORE_DECLARED):
        raise HTTPException(422, f"mode must be {LISTED_ONLY} or {FULL_STORE_DECLARED}")
    store = require_store(principal)
    ctx = ImportContext(principal.tenant_id, store, principal.user_id, principal.role, principal.request_id)
    try:
        outcome = run_import(conn, ctx, storage, kind=kind, filename=filename, data=data, idempotency_key=idempotency_key,
                             mode=mode, now_fn=request.app.state.now_fn)
    except IdempotencyConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except PermissionDenied as exc:
        raise HTTPException(403, str(exc)) from None
    body = {"batch_id": outcome.batch_id, "status": outcome.status, "replayed": outcome.replayed, "summary": outcome.summary}
    return JSONResponse(body, status_code=200 if outcome.status == "posted" else 422)


@router.post("/imports/sales")
def import_sales(request: Request, mode: str = Query(LISTED_ONLY), filename: str | None = Query(None, max_length=200),
                 idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
                 principal: Principal = Depends(PermissionRequired(Permission.SALES_IMPORT)),
                 conn: psycopg.Connection = Depends(get_conn), data: bytes = Depends(read_upload)):
    """The day's POS file (CSV in the request body). Posted whole or not at all; sending it again changes nothing."""
    return _import(SALES, request, principal, conn, data, mode, filename, idempotency_key)


@router.post("/imports/receipts")
def import_receipts(request: Request, filename: str | None = Query(None, max_length=200),
                    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
                    principal: Principal = Depends(PermissionRequired(Permission.RECEIPTS_IMPORT)),
                    conn: psycopg.Connection = Depends(get_conn), data: bytes = Depends(read_upload)):
    """The day's goods-received file (CSV in the request body)."""
    return _import(RECEIPTS, request, principal, conn, data, LISTED_ONLY, filename, idempotency_key)


@router.get("/imports")
def list_imports(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 principal: Principal = Depends(PermissionRequired(Permission.IMPORTS_READ)),
                 conn: psycopg.Connection = Depends(get_conn)):
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        rows = conn.execute("SELECT id, source_type, status, summary, created_by, created_at FROM import_batches "
                            "WHERE store_id = %s ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s", (store, limit, offset)).fetchall()
    keep = ("filename", "bytes", "mode", "created", "reversed", "unchanged", "quarantined", "lots_created", "undated_lots", "errors", "warnings")
    return [{"batch_id": str(r["id"]), "source_type": r["source_type"], "status": r["status"], "created_by": as_text(r["created_by"]),
             "created_at": r["created_at"].isoformat(), **{k: r["summary"][k] for k in keep if k in r["summary"]}} for r in rows]


@router.get("/imports/{batch_id}/file")
def import_file(batch_id: uuid.UUID, request: Request, principal: Principal = Depends(PermissionRequired(Permission.IMPORTS_READ)),
                conn: psycopg.Connection = Depends(get_conn)):
    """The original upload, exactly as received."""
    store = require_store(principal)
    storage = request.app.state.storage
    if storage is None:
        raise HTTPException(503, "file storage is not configured")
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        row = conn.execute("SELECT file_key, summary FROM import_batches WHERE store_id = %s AND id = %s", (store, batch_id)).fetchone()
        if row is None or not row["file_key"]:
            raise HTTPException(404, "no such import")
        audit(conn, principal, "import.file_downloaded", "import_batch", str(batch_id))
    try:
        data = storage.get(principal.tenant_id, row["file_key"])
    except StorageError:
        raise HTTPException(404, "the original file is not available") from None
    name = safe_filename(row["summary"].get("filename"))
    return Response(data, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------------------------------------------------------------- background jobs (plan step 2.7)

JOB_STATUSES = ("queued", "running", "done", "dead")
JOB_LIST_COLUMNS = ("id, kind, status, attempts, max_attempts, retry_count, last_error, run_after, created_at, started_at, finished_at, store_id, created_by, request_id")


def _job_summary(r) -> dict:
    return {"id": r["id"], "kind": r["kind"], "status": r["status"], "attempts": r["attempts"], "max_attempts": r["max_attempts"],
            "retry_count": r["retry_count"], "last_error": r["last_error"], "run_after": r["run_after"].isoformat(),
            "created_at": r["created_at"].isoformat(), "started_at": r["started_at"].isoformat() if r["started_at"] else None,
            "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None, "store_id": as_text(r["store_id"]),
            "created_by": as_text(r["created_by"]), "request_id": r["request_id"]}


@router.get("/jobs")
def list_jobs(status: str | None = Query(None), kind: str | None = Query(None, max_length=100), limit: int = Query(50, ge=1, le=200),
              offset: int = Query(0, ge=0), principal: Principal = Depends(PermissionRequired(Permission.JOBS_READ)),
              conn: psycopg.Connection = Depends(get_conn)):
    """Background jobs, newest first. `status=dead` is the dead-letter list: what failed, why, and how many times."""
    if status is not None and status not in JOB_STATUSES:
        raise HTTPException(422, f"status must be one of {', '.join(JOB_STATUSES)}")
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        rows = conn.execute(f"SELECT {JOB_LIST_COLUMNS} FROM jobs WHERE (store_id IS NULL OR store_id = ANY(%s::uuid[])) "
                            "AND (%s::text IS NULL OR status = %s) AND (%s::text IS NULL OR kind = %s) ORDER BY id DESC LIMIT %s OFFSET %s",
                            (list(principal.store_ids), status, status, kind, kind, limit, offset)).fetchall()
    return [_job_summary(r) for r in rows]


def _visible_job(conn, principal: Principal, job_id: int):
    row = conn.execute(f"SELECT {JOB_LIST_COLUMNS}, payload, result, attempt_log FROM jobs WHERE id = %s", (job_id,)).fetchone()
    if row is None or (row["store_id"] is not None and str(row["store_id"]) not in principal.store_ids):
        raise HTTPException(404, "no such job")
    return row


@router.get("/jobs/{job_id}")
def job_detail(job_id: int, principal: Principal = Depends(PermissionRequired(Permission.JOBS_READ)),
               conn: psycopg.Connection = Depends(get_conn)):
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        row = _visible_job(conn, principal, job_id)
    return {**_job_summary(row), "payload": row["payload"], "result": row["result"], "attempt_log": row["attempt_log"]}


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: int, principal: Principal = Depends(PermissionRequired(Permission.JOBS_RETRY)),
              conn: psycopg.Connection = Depends(get_conn)):
    """Send a dead job back to the queue with its attempts reset. Only dead jobs can be retried."""
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        before = _visible_job(conn, principal, job_id)
        outcome = conn.execute("SELECT app_retry_job(%s) AS outcome", (job_id,)).fetchone()["outcome"]
        if outcome == "retried":
            audit(conn, principal, "job.retried", "job", str(job_id), before={"status": before["status"], "last_error": before["last_error"]},
                  after={"status": "queued"})
    if outcome == "not_found":
        raise HTTPException(404, "no such job")
    if outcome in ("not_dead", "duplicate"):
        raise HTTPException(409, "only a dead job can be retried" if outcome == "not_dead" else "the same work is already queued or running")
    return {"id": job_id, "status": "queued"}


@router.get("/internal/jobs/drain")
def drain_jobs(request: Request, limit: int = Query(5, ge=1, le=50), budget: float = Query(20, gt=0, le=120)):
    """Run ready jobs. Called by the platform's scheduler (e.g. Vercel Cron) with `Authorization: Bearer <CRON_SECRET>`."""
    settings = request.app.state.settings
    if not settings.cron_secret or not settings.worker_database_url:
        raise HTTPException(503, "job draining is not configured")
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.encode(), settings.cron_secret.encode()):
        raise HTTPException(401, "invalid credentials", headers={"WWW-Authenticate": "Bearer"})
    conn = connect(settings.worker_database_url)
    try:
        stats = drain(conn, request.app.state.job_handlers, services={"storage": request.app.state.storage, "now_fn": request.app.state.now_fn}, budget_seconds=budget, limit=limit)
    finally:
        conn.close()
    return asdict(stats)


# ---------------------------------------------------------------- analysis snapshots, planning and inventory status (plan step 3.1)

INLINE_MAX_SKUS = 400          # bigger stores are analysed by the job runner, not inside a request
INVENTORY_COLUMNS = ("sku", "item_name", "category", "barcode", "status", "critical", "current_units", "days_cover", "daily_units", "pending_units",
                     "next_delivery_day")          # what every role may see: stock and cover, never costs, prices or margins


class AnalysisIn(BaseModel):
    as_of: date | None = None


def _run_id(value: str) -> str:
    if value != LATEST:
        try:
            return str(uuid.UUID(value))
        except ValueError:
            raise HTTPException(422, "run id must be a UUID or 'latest'") from None
    return value


def _run_or_404(conn, store: str, run_id: str):
    row = current_run(conn, store, _run_id(run_id))
    if row is None:
        raise HTTPException(404, "no such analysis" if run_id != LATEST else "no analysis has been run for this store yet; POST /analysis/runs")
    return row


@router.post("/analysis/runs")
def start_analysis(body: AnalysisIn, request: Request, principal: Principal = Depends(PermissionRequired(Permission.ANALYSIS_RUN)),
                   conn: psycopg.Connection = Depends(get_conn)):
    """Analyse the store now (or as it stood at the end of a past day) and keep the result as a snapshot. The same data gives the same
    snapshot. Small stores answer at once (201 new, 200 reused); large ones are queued for the job runner (202)."""
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        skus = conn.execute("SELECT count(*) AS n FROM products WHERE store_id = %s", (store,)).fetchone()["n"]
    if skus > INLINE_MAX_SKUS:
        job = enqueue(conn, principal.tenant_id, ANALYSIS_JOB, {"as_of": body.as_of.isoformat() if body.as_of else None}, user_id=principal.user_id,
                      store_id=store, dedupe_key=f"analysis:{store}:{body.as_of or 'now'}")
        return JSONResponse({"status": "queued", "job_id": job.job_id, "already_queued": not job.created}, status_code=202)
    try:
        result = run_analysis(conn, AnalysisContext(principal.tenant_id, store, principal.user_id, principal.request_id), as_of=body.as_of,
                              now_fn=request.app.state.now_fn)
    except AnalysisError as exc:
        raise HTTPException(422, str(exc)) from None
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        row = current_run(conn, store, result.run_id)
    return JSONResponse({"reused": not result.created, "run": {**run_summary(row), "summary": row["summary"], "quality": row["quality"]}},
                        status_code=201 if result.created else 200)


@router.get("/analysis/runs")
def list_analysis_runs(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                       principal: Principal = Depends(PermissionRequired(Permission.PLANNING_READ)), conn: psycopg.Connection = Depends(get_conn)):
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        rows = conn.execute(f"SELECT {RUN_COLUMNS} FROM analysis_runs WHERE store_id = %s ORDER BY as_of DESC, created_at DESC, id DESC LIMIT %s OFFSET %s",
                            (store, limit, offset)).fetchall()
    return [run_summary(r) for r in rows]


@router.get("/analysis/runs/{run_id}")
def analysis_run_detail(run_id: str, principal: Principal = Depends(PermissionRequired(Permission.PLANNING_READ)),
                        conn: psycopg.Connection = Depends(get_conn)):
    """One snapshot with its headline numbers and data-quality score. `run_id` may be `latest`."""
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        row = _run_or_404(conn, store, run_id)
        counts = {r["name"]: r["row_count"] for r in conn.execute("SELECT name, row_count FROM analysis_tables WHERE store_id = %s AND run_id = %s",
                                                                   (store, row["id"])).fetchall()}
    return {**run_summary(row), "summary": row["summary"], "quality": row["quality"], "tables": counts}


@router.get("/analysis/runs/{run_id}/tables/{name}")
def analysis_table(run_id: str, name: str, limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0),
                   principal: Principal = Depends(PermissionRequired(Permission.PLANNING_READ)), conn: psycopg.Connection = Depends(get_conn)):
    """A table of the engine's output, exactly as computed, one object per row (skus, categories, silent, order_lines, lots, markdowns, margins, counts, issues)."""
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        row = _run_or_404(conn, store, run_id)
        table = read_table(conn, store, str(row["id"]), name)
    if table is None:
        raise HTTPException(404, f"no such table; choose one of {', '.join(ANALYSIS_TABLES)}")
    columns = table["columns"]
    return {"run_id": str(row["id"]), "name": name, "columns": columns, "total": len(table["rows"]), "limit": limit, "offset": offset,
            "rows": [dict(zip(columns, r)) for r in table["rows"][offset:offset + limit]]}


def _recommendation(r) -> dict:
    return {"id": str(r["id"]), "run_id": str(r["run_id"]), "kind": r["kind"], "subject_key": r["subject_key"], "sku": r["sku"], "supplier_id": r["supplier_id"],
            "title": r["title"], "detail": r["detail"], "priority": float(r["priority"])}


@router.get("/planning/recommendations")
def list_recommendations(kind: str | None = Query(None), run_id: str = Query(LATEST), limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                         principal: Principal = Depends(PermissionRequired(Permission.PLANNING_READ)), conn: psycopg.Connection = Depends(get_conn)):
    """What the latest analysis suggests a person do, most important first within each kind. Add `run_id` to see an older snapshot's."""
    if kind is not None and kind not in RECOMMENDATION_KINDS:
        raise HTTPException(422, f"kind must be one of {', '.join(RECOMMENDATION_KINDS)}")
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        run = _run_or_404(conn, store, run_id)
        rows = conn.execute("SELECT * FROM recommendations WHERE store_id = %s AND run_id = %s AND (%s::text IS NULL OR kind = %s) "
                            "ORDER BY array_position(%s::text[], kind), priority DESC, subject_key LIMIT %s OFFSET %s",
                            (store, run["id"], kind, kind, list(RECOMMENDATION_KINDS), limit, offset)).fetchall()
        total = conn.execute("SELECT count(*) AS n FROM recommendations WHERE store_id = %s AND run_id = %s AND (%s::text IS NULL OR kind = %s)",
                             (store, run["id"], kind, kind)).fetchone()["n"]
    return {"run": {"id": str(run["id"]), "as_of": run["as_of"].isoformat()}, "total": total, "items": [_recommendation(r) for r in rows]}


@router.get("/planning/recommendations/{recommendation_id}")
def recommendation_detail(recommendation_id: uuid.UUID, principal: Principal = Depends(PermissionRequired(Permission.PLANNING_READ)),
                          conn: psycopg.Connection = Depends(get_conn)):
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        row = conn.execute("SELECT * FROM recommendations WHERE store_id = %s AND id = %s", (store, recommendation_id)).fetchone()
    if row is None:
        raise HTTPException(404, "no such recommendation")
    return {**_recommendation(row), "payload": row["payload"]}


def inventory_urgency(item: dict) -> tuple:
    """Critical products first, then the least cover, products without a cover figure last, then by SKU."""
    cover = item["days_cover"]
    return (not item["critical"], cover is None, cover if cover is not None else 0, item["sku"])


@router.get("/inventory/status")
def inventory_status(status: str | None = Query(None), category: str | None = Query(None), critical: bool | None = Query(None),
                     q: str | None = Query(None, max_length=100), limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                     principal: Principal = Depends(PermissionRequired(Permission.INVENTORY_READ)), conn: psycopg.Connection = Depends(get_conn)):
    """Stock and cover per product from the latest analysis: most urgent first. Costs, prices and margins are not part of this view."""
    store = require_store(principal)
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        run = _run_or_404(conn, store, LATEST)
        table = read_table(conn, store, str(run["id"]), "skus")
    columns = table["columns"]
    items = [dict(zip(columns, r)) for r in table["rows"]]
    needle = q.lower() if q else None
    items = [i for i in items if (status is None or i["status"] == status) and (category is None or i["category"] == category)
             and (critical is None or bool(i["critical"]) == critical) and (needle is None or needle in i["sku"].lower() or needle in i["item_name"].lower())]
    items.sort(key=inventory_urgency)
    return {"run": {"id": str(run["id"]), "as_of": run["as_of"].isoformat()}, "total": len(items), "limit": limit, "offset": offset,
            "items": [{k: i[k] for k in INVENTORY_COLUMNS} for i in items[offset:offset + limit]]}


# ---------------------------------------------------------------- the approval workflow (plan step 3.2)

class LineIn(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    units: Decimal = Field(gt=0, max_digits=12, decimal_places=3)
    unit_cost: Decimal | None = Field(None, gt=0, max_digits=12, decimal_places=4)
    case_pack: int | None = Field(None, ge=1, le=10000)


class PurchaseOrderIn(BaseModel):
    supplier_id: str = Field(min_length=1, max_length=64)
    delivery_on: date
    lines: list[LineIn] = Field(min_length=1, max_length=500)
    notes: str = Field("", max_length=500)


class FromRecommendationsIn(BaseModel):
    recommendation_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)


class EditIn(BaseModel):
    expected_version: int = Field(ge=1)
    delivery_on: date | None = None
    lines: list[LineIn] | None = Field(None, min_length=1, max_length=500)
    notes: str | None = Field(None, max_length=500)


class NoteIn(BaseModel):
    note: str = Field("", max_length=500)


class PolicyIn(BaseModel):
    weekly_budget: Decimal | None = Field(None, ge=0, max_digits=14, decimal_places=2)
    owner_approval_above: Decimal | None = Field(None, ge=0, max_digits=14, decimal_places=2)


def _workflow(request: Request, principal: Principal) -> WorkflowContext:
    return WorkflowContext(principal.tenant_id, require_store(principal), principal.user_id, principal.role, principal.request_id)


def _workflow_call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except PolicyBlocked as exc:
        return JSONResponse({"detail": str(exc), "findings": exc.findings}, status_code=exc.status)
    except WorkflowError as exc:
        raise HTTPException(exc.status, str(exc)) from None


def _line_dicts(lines: list[LineIn] | None):
    return None if lines is None else [l.model_dump() for l in lines]


@router.post("/workflow/purchase-orders")
def create_order_draft(body: PurchaseOrderIn, request: Request, idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
                       principal: Principal = Depends(PermissionRequired(Permission.ORDERS_PREPARE)), conn: psycopg.Connection = Depends(get_conn)):
    """A purchase order as a DRAFT: nothing is ordered until it is submitted, approved and placed. The same Idempotency-Key gives the same draft."""
    if idempotency_key is not None and not IDEMPOTENCY_KEY.match(idempotency_key):
        raise HTTPException(400, "Idempotency-Key must be 1-128 letters, digits or . _ : -")
    result = _workflow_call(create_purchase_order, conn, _workflow(request, principal), supplier_id=body.supplier_id, delivery_on=body.delivery_on,
                            lines=_line_dicts(body.lines), notes=body.notes, idempotency_key=idempotency_key, now_fn=request.app.state.now_fn)
    if isinstance(result, JSONResponse):
        return result
    item, created = result
    return JSONResponse({"item": item, "replayed": not created}, status_code=201 if created else 200)


@router.post("/workflow/purchase-orders/from-recommendations")
def drafts_from_recommendations(body: FromRecommendationsIn, request: Request, principal: Principal = Depends(PermissionRequired(Permission.ORDERS_PREPARE)),
                                conn: psycopg.Connection = Depends(get_conn)):
    """One draft per supplier from the chosen reorder recommendations. Advice already in an open order is skipped and reported, not duplicated."""
    result = _workflow_call(create_from_recommendations, conn, _workflow(request, principal), [str(i) for i in body.recommendation_ids], now_fn=request.app.state.now_fn)
    return result if isinstance(result, JSONResponse) else JSONResponse(result, status_code=201 if result["created"] else 200)


@router.get("/workflow/items")
def list_workflow_items(request: Request, state: str | None = Query(None), kind: str | None = Query(None), limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        principal: Principal = Depends(PermissionRequired(Permission.PLANNING_READ)), conn: psycopg.Connection = Depends(get_conn)):
    if state is not None and state not in [s.value for s in WorkflowState]:
        raise HTTPException(422, f"state must be one of {', '.join(s.value for s in WorkflowState)}")
    return _workflow_call(list_items, conn, _workflow(request, principal), state=state, kind=kind, limit=limit, offset=offset)


@router.get("/workflow/items/{item_id}")
def workflow_item(item_id: uuid.UUID, request: Request, principal: Principal = Depends(PermissionRequired(Permission.PLANNING_READ)),
                  conn: psycopg.Connection = Depends(get_conn)):
    """One item with its full history: who did what, when, and what it looked like before and after."""
    return _workflow_call(get_item, conn, _workflow(request, principal), item_id)


@router.patch("/workflow/items/{item_id}")
def edit_workflow_item(item_id: uuid.UUID, body: EditIn, request: Request, principal: Principal = Depends(PermissionRequired(Permission.ORDERS_PREPARE)),
                       conn: psycopg.Connection = Depends(get_conn)):
    """Change a DRAFT (delivery date, lines, notes). Say which version you saw: a stale edit is refused."""
    item = _workflow_call(update_draft, conn, _workflow(request, principal), item_id, expected_version=body.expected_version, delivery_on=body.delivery_on,
                          lines=_line_dicts(body.lines), notes=body.notes, now_fn=request.app.state.now_fn)
    return item if isinstance(item, JSONResponse) else {"item": item}


def _act(action: str, item_id, body: NoteIn, request: Request, principal: Principal, conn):
    result = _workflow_call(transition, conn, _workflow(request, principal), item_id, action, note=body.note, now_fn=request.app.state.now_fn)
    if isinstance(result, JSONResponse):
        return result
    item, replayed = result
    return {"item": item, "replayed": replayed}


@router.post("/workflow/items/{item_id}/submit")
def submit_item(item_id: uuid.UUID, request: Request, body: NoteIn = NoteIn(), principal: Principal = Depends(PermissionRequired(Permission.ORDERS_PREPARE)),
                conn: psycopg.Connection = Depends(get_conn)):
    """Send a draft for approval. It must pass the policy checks (422 with the findings if not)."""
    return _act("submit", item_id, body, request, principal, conn)


@router.post("/workflow/items/{item_id}/withdraw")
def withdraw_item(item_id: uuid.UUID, request: Request, body: NoteIn = NoteIn(), principal: Principal = Depends(PermissionRequired(Permission.ORDERS_PREPARE)),
                  conn: psycopg.Connection = Depends(get_conn)):
    """Take a submitted item back to draft to change it."""
    return _act("withdraw", item_id, body, request, principal, conn)


@router.post("/workflow/items/{item_id}/cancel")
def cancel_item(item_id: uuid.UUID, request: Request, body: NoteIn = NoteIn(), principal: Principal = Depends(PermissionRequired(Permission.ORDERS_PREPARE)),
                conn: psycopg.Connection = Depends(get_conn)):
    return _act("cancel", item_id, body, request, principal, conn)


@router.post("/workflow/items/{item_id}/approve")
def approve_item(item_id: uuid.UUID, request: Request, body: NoteIn = NoteIn(), principal: Principal = Depends(PermissionRequired(Permission.ORDERS_PLACE)),
                 conn: psycopg.Connection = Depends(get_conn)):
    """Approve AND place the order, once. Approving again returns the same result (`replayed`) and places nothing more."""
    return _act("approve", item_id, body, request, principal, conn)


@router.post("/workflow/items/{item_id}/reject")
def reject_item(item_id: uuid.UUID, request: Request, body: NoteIn = NoteIn(), principal: Principal = Depends(PermissionRequired(Permission.ORDERS_PLACE)),
                conn: psycopg.Connection = Depends(get_conn)):
    """Reject a submitted item. A reason is required."""
    return _act("reject", item_id, body, request, principal, conn)


@router.post("/workflow/items/{item_id}/retry")
def retry_item(item_id: uuid.UUID, request: Request, body: NoteIn = NoteIn(), principal: Principal = Depends(PermissionRequired(Permission.ORDERS_PLACE)),
               conn: psycopg.Connection = Depends(get_conn)):
    """Try placing an approved order again after a failure (no second approval needed)."""
    return _act("retry", item_id, body, request, principal, conn)


@router.get("/workflow/policy")
def workflow_policy(request: Request, principal: Principal = Depends(PermissionRequired(Permission.PLANNING_READ)), conn: psycopg.Connection = Depends(get_conn)):
    ctx = _workflow(request, principal)
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        return get_policy(conn, ctx)


@router.put("/workflow/policy")
def put_workflow_policy(body: PolicyIn, request: Request, principal: Principal = Depends(PermissionRequired(Permission.WORKFLOW_POLICY)),
                        conn: psycopg.Connection = Depends(get_conn)):
    """The owner sets the weekly purchase budget and the order size above which only the owner may approve. Empty means no limit."""
    result = _workflow_call(set_policy, conn, _workflow(request, principal), weekly_budget=body.weekly_budget, owner_approval_above=body.owner_approval_above)
    return result
