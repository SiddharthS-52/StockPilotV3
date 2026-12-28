"""Endpoints. Every route either declares ONE permission (`PermissionRequired`), requires only a signed-in
user (`Authenticated`), or is listed in PUBLIC_ROUTES. tests/api/test_permission_matrix.py checks all of them."""
from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..domain.barcodes import resolve_scan
from ..domain.permissions import Permission, Role
from ..persistence.db import tenant_tx, user_tx
from .deps import (EMAIL, Authenticated, Identity, Principal, PermissionRequired, audit, get_conn, require_store)

router = APIRouter()
PUBLIC_ROUTES = {("GET", "/health")}


def as_text(value):
    return None if value is None else str(value)


# ---------------------------------------------------------------- public and identity

@router.get("/health")
def health():
    return {"ok": True}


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
    return [{"sku": r["sku"], "item_name": r["item_name"], "category": r["category"], "on_hand": str(r["on_hand"].normalize() if r["on_hand"] else 0)}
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


@router.get("/audit-events")
def audit_events(limit: int = Query(50, ge=1, le=500),
                 principal: Principal = Depends(PermissionRequired(Permission.AUDIT_READ)),
                 conn: psycopg.Connection = Depends(get_conn)):
    with tenant_tx(conn, principal.tenant_id, principal.user_id):
        rows = conn.execute("SELECT id, action, entity_type, entity_id, actor_user_id, occurred_at, request_id "
                            "FROM audit_events ORDER BY id DESC LIMIT %s", (limit,)).fetchall()
    return [{"id": r["id"], "action": r["action"], "entity_type": r["entity_type"], "entity_id": r["entity_id"],
             "actor_user_id": as_text(r["actor_user_id"]), "occurred_at": r["occurred_at"].isoformat(), "request_id": r["request_id"]}
            for r in rows]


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
