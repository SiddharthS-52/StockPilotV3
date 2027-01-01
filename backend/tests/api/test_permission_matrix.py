"""Plan step 2.4: the permission matrix, tested against EVERY endpoint.

The routes are discovered from the application. An endpoint added without declaring a permission (or
being listed as public) fails here, and every role is exercised against every endpoint.
"""
from __future__ import annotations

import uuid

import pytest

from app.api.deps import Authenticated, PermissionRequired
from app.api.routes import PUBLIC_ROUTES, SECRET_ROUTES, router
from app.domain.permissions import Permission, Role, can
from app.persistence import provision
from app.persistence.db import connect

DUMMY = str(uuid.uuid4())

# The matrix as people read it. Changing who may do what means changing THIS table on purpose.
ALL, MANAGERS, OWNER_ONLY = {"owner", "manager", "staff"}, {"owner", "manager"}, {"owner"}
EXPECTED = {
    ("GET", "/stores"): ALL, ("GET", "/inventory/balances"): ALL, ("POST", "/scans/resolve"): ALL,
    ("GET", "/audit-events"): MANAGERS, ("GET", "/audit-events/{event_id}"): MANAGERS, ("GET", "/team/members"): MANAGERS,
    ("POST", "/team/invitations"): OWNER_ONLY, ("PATCH", "/team/members/{membership_id}"): OWNER_ONLY,
    ("DELETE", "/team/members/{membership_id}"): OWNER_ONLY,
    ("POST", "/imports/sales"): MANAGERS, ("POST", "/imports/receipts"): MANAGERS,
    ("GET", "/imports"): MANAGERS, ("GET", "/imports/{batch_id}/file"): MANAGERS,
    ("POST", "/analysis/runs"): MANAGERS, ("GET", "/analysis/runs"): MANAGERS, ("GET", "/analysis/runs/{run_id}"): MANAGERS,
    ("GET", "/analysis/runs/{run_id}/tables/{name}"): MANAGERS, ("GET", "/planning/recommendations"): MANAGERS,
    ("GET", "/planning/recommendations/{recommendation_id}"): MANAGERS, ("GET", "/inventory/status"): ALL,
    ("POST", "/workflow/purchase-orders"): MANAGERS, ("POST", "/workflow/purchase-orders/from-recommendations"): MANAGERS,
    ("GET", "/workflow/items"): MANAGERS, ("GET", "/workflow/items/{item_id}"): MANAGERS, ("PATCH", "/workflow/items/{item_id}"): MANAGERS,
    ("POST", "/workflow/items/{item_id}/submit"): MANAGERS, ("POST", "/workflow/items/{item_id}/withdraw"): MANAGERS,
    ("POST", "/workflow/items/{item_id}/cancel"): MANAGERS, ("POST", "/workflow/items/{item_id}/approve"): MANAGERS,
    ("POST", "/workflow/items/{item_id}/reject"): MANAGERS, ("POST", "/workflow/items/{item_id}/retry"): MANAGERS,
    ("GET", "/workflow/policy"): MANAGERS, ("PUT", "/workflow/policy"): OWNER_ONLY,
    ("GET", "/jobs"): MANAGERS, ("GET", "/jobs/{job_id}"): MANAGERS, ("POST", "/jobs/{job_id}/retry"): MANAGERS,
}
AUTH_ONLY = {("GET", "/me"), ("POST", "/invitations/accept")}


def endpoints():
    for route in router.routes:
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            yield method, route.path, route


def declared(route):
    """('permission', P) | ('auth', None) | ('public', None) | ('missing', None) for one route."""
    for dep in route.dependant.dependencies:
        if isinstance(dep.call, PermissionRequired):
            return "permission", dep.call.permission
        if isinstance(dep.call, Authenticated):
            return "auth", None
    return "missing", None


def send(client, method, path, headers=None):
    url = path.replace("{membership_id}", DUMMY).replace("{batch_id}", DUMMY).replace("{job_id}", "999999999").replace("{item_id}", DUMMY).replace("{event_id}", "999999999").replace("{run_id}", "latest").replace("{name}", "skus").replace("{recommendation_id}", DUMMY)
    body = {"json": {}} if method in ("POST", "PATCH", "PUT") else {}
    return client.request(method, url, headers=headers or {}, **body)


def test_every_endpoint_declares_exactly_one_permission_or_is_explicitly_public_or_auth_only():
    undeclared = [(m, p) for m, p, r in endpoints() if declared(r)[0] == "missing" and (m, p) not in PUBLIC_ROUTES | SECRET_ROUTES]
    assert undeclared == [], f"endpoints with no permission: {undeclared}"
    assert not [(m, p) for m, p, r in endpoints() if declared(r)[0] != "missing" and (m, p) in PUBLIC_ROUTES | SECRET_ROUTES]


def test_the_written_matrix_covers_every_endpoint_and_agrees_with_the_code():
    found = {(m, p): declared(r) for m, p, r in endpoints() if (m, p) not in PUBLIC_ROUTES | SECRET_ROUTES}
    assert set(found) == set(EXPECTED) | AUTH_ONLY, "update EXPECTED when an endpoint is added or removed"
    for key, (kind, permission) in found.items():
        if kind == "permission":
            assert {role.value for role in Role if can(role, permission)} == EXPECTED[key], key


@pytest.mark.parametrize("method,path", sorted(EXPECTED))
@pytest.mark.parametrize("role", ["owner", "manager", "staff"])
def test_each_role_gets_exactly_what_the_matrix_says_on_each_endpoint(client, org_a, method, path, role):
    response = send(client, method, path, org_a.headers(role, tenant=True, store=True))
    if role in EXPECTED[(method, path)]:
        assert response.status_code not in (401, 403), (role, method, path, response.status_code, response.text)
    else:
        assert response.status_code == 403, (role, method, path, response.status_code)


@pytest.mark.parametrize("method,path", sorted(EXPECTED | {k: None for k in AUTH_ONLY}))
def test_no_token_means_401_on_every_protected_endpoint(client, method, path):
    response = send(client, method, path)
    assert response.status_code == 401 and response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("method,path", sorted(EXPECTED | {k: None for k in AUTH_ONLY}))
@pytest.mark.parametrize("bad", ["Bearer garbage", "Basic abc", "Bearer ", "bearer"])
def test_a_bad_credential_means_401_everywhere(client, method, path, bad):
    assert send(client, method, path, {"Authorization": bad}).status_code == 401


@pytest.mark.parametrize("method,path", sorted(EXPECTED))
def test_a_signed_in_user_with_no_organisation_is_refused_everywhere(client, signer, method, path):
    token = signer.token(f"lonely-{uuid.uuid4().hex}", email="lonely@x.test")
    assert send(client, method, path, {"Authorization": f"Bearer {token}"}).status_code == 403


@pytest.mark.parametrize("method,path", sorted(EXPECTED))
def test_an_expired_token_is_refused_even_for_the_owner(client, org_a, method, path):
    assert send(client, method, path, org_a.headers("owner", tenant=True, expires_in=-300)).status_code == 401


def test_the_public_endpoint_needs_nothing_and_everything_else_is_not_public(client):
    assert client.get("/health").json() == {"ok": True}
    assert PUBLIC_ROUTES == {("GET", "/health"), ("GET", "/ready")}
    assert SECRET_ROUTES == {("GET", "/internal/jobs/drain")}                           # a secret, not a person: tested in test_jobs_api.py


def test_a_role_change_takes_effect_on_the_next_request(client, org_a, database):
    """Permissions come from the database, not the token: demoting someone works immediately."""
    token_headers = org_a.headers("manager", tenant=True, store=True)
    assert client.get("/audit-events", headers=token_headers).status_code == 200
    with connect(database[provision.APP]) as c:
        from app.persistence.db import tenant_tx
        with tenant_tx(c, org_a.tenant, org_a.users["owner"]):
            c.execute("UPDATE memberships SET role = 'staff' WHERE user_id = %s", (org_a.users["manager"],))
    try:
        assert client.get("/audit-events", headers=token_headers).status_code == 403
    finally:
        with connect(database[provision.APP]) as c:
            with tenant_tx(c, org_a.tenant, org_a.users["owner"]):
                c.execute("UPDATE memberships SET role = 'manager' WHERE user_id = %s", (org_a.users["manager"],))
