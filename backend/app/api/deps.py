"""Request dependencies: who is calling, for which tenant and store, and may they do this?

Resolution order (each step can end the request): bearer token (401) -> identity provisioned ->
tenant chosen from the user's OWN memberships (400/403) -> store chosen from the stores that membership
may use (403) -> role checked against the permission this endpoint declared (403).
Nothing the client sends is trusted except as a CHOICE among what the database says they may use.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Iterator

import psycopg
from fastapi import Depends, HTTPException, Request

from ..domain.permissions import Permission, Role, can
from ..observability import bind
from ..persistence.db import connect, tenant_tx, user_tx
from .jwt_auth import AuthError, AuthUnavailable, Claims

TENANT_HEADER, STORE_HEADER = "X-Tenant-Id", "X-Store-Id"


@dataclass(frozen=True)
class Identity:
    user_id: str
    claims: Claims


@dataclass(frozen=True)
class Principal:
    user_id: str
    subject: str
    email: str | None
    email_verified: bool
    tenant_id: str
    membership_id: str
    role: Role
    store_ids: frozenset[str]
    store_id: str | None
    request_id: str


def get_conn(request: Request) -> Iterator[psycopg.Connection]:
    conn = connect(request.app.state.settings.database_url)
    try:
        yield conn
    finally:
        conn.close()


def get_identity(request: Request, conn: psycopg.Connection = Depends(get_conn)) -> Identity:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(401, "authentication required", headers={"WWW-Authenticate": "Bearer"})
    try:
        claims = request.app.state.verifier.verify(token.strip())
    except AuthError as exc:
        request.state.auth_failure = exc.reason
        raise HTTPException(401, "invalid or expired token", headers={"WWW-Authenticate": "Bearer"}) from None
    except AuthUnavailable:
        raise HTTPException(503, "sign-in is temporarily unavailable") from None
    user_id = conn.execute("SELECT app_provision_user(%s, %s, %s) AS id", (claims.subject, claims.email, claims.name)).fetchone()["id"]
    bind(user_id=user_id)
    return Identity(str(user_id), claims)


class Authenticated:
    """Marks an endpoint that needs a signed-in user but not (yet) a tenant, e.g. /me and accepting an invitation."""

    permission = None

    def __call__(self, identity: Identity = Depends(get_identity)) -> Identity:
        return identity


class PermissionRequired:
    """The one declaration every tenant endpoint makes. The permission matrix test reads `.permission`."""

    def __init__(self, permission: Permission):
        self.permission = permission

    def __call__(self, request: Request, identity: Identity = Depends(get_identity),
                 conn: psycopg.Connection = Depends(get_conn)) -> Principal:
        with user_tx(conn, identity.user_id):
            memberships = conn.execute("SELECT id, tenant_id, role FROM memberships ORDER BY created_at").fetchall()
        if not memberships:
            raise HTTPException(403, "you do not belong to any organisation")
        wanted = request.headers.get(TENANT_HEADER)
        if wanted:
            if not _is_uuid(wanted):
                raise HTTPException(400, f"{TENANT_HEADER} must be a UUID")
            chosen = next((m for m in memberships if str(m["tenant_id"]) == wanted), None)
            if chosen is None:
                raise HTTPException(403, "you do not have access to that organisation")
        elif len(memberships) == 1:
            chosen = memberships[0]
        else:
            raise HTTPException(400, f"you belong to several organisations; choose one with {TENANT_HEADER}")
        tenant_id = str(chosen["tenant_id"])
        bind(tenant_id=tenant_id, role=chosen["role"])
        with tenant_tx(conn, tenant_id, identity.user_id):
            tenant = conn.execute("SELECT status FROM tenants").fetchone()
            stores = {str(r["id"]) for r in conn.execute(
                "SELECT s.id FROM stores s JOIN membership_stores ms ON ms.store_id = s.id AND ms.membership_id = %s "
                "WHERE s.status = 'active'", (chosen["id"],)).fetchall()}
        if tenant is None or tenant["status"] != "active":
            raise HTTPException(403, "this organisation is not active")
        role = Role(chosen["role"])
        store_header = request.headers.get(STORE_HEADER)
        if store_header:
            if store_header not in stores:
                raise HTTPException(403, "you do not have access to that store")
            store_id = store_header
        else:
            store_id = next(iter(stores)) if len(stores) == 1 else None
        bind(store_id=store_id)
        if not can(role, self.permission):
            raise HTTPException(403, f"your role ({role.value}) may not do this")
        principal = Principal(identity.user_id, identity.claims.subject, identity.claims.email, identity.claims.email_verified,
                              tenant_id, str(chosen["id"]), role, frozenset(stores), store_id, request.state.request_id)
        request.state.principal = principal
        return principal


def require_store(principal: Principal) -> str:
    if principal.store_id is None:
        raise HTTPException(400, f"this request needs a store; choose one with {STORE_HEADER}")
    return principal.store_id


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def audit(conn: psycopg.Connection, principal: Principal, action: str, entity_type: str, entity_id: str | None,
          before=None, after=None) -> None:
    from psycopg.types.json import Jsonb
    conn.execute("INSERT INTO audit_events (tenant_id, store_id, actor_user_id, action, entity_type, entity_id, before_json, after_json, request_id) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (principal.tenant_id, principal.store_id, principal.user_id, action, entity_type, entity_id,
                  Jsonb(before) if before is not None else None, Jsonb(after) if after is not None else None, principal.request_id))
