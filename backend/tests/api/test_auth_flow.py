"""Who the caller is, which organisation and store they mean, and that nothing the client sends is trusted."""
from __future__ import annotations

import uuid

import psycopg

from app.persistence import provision
from app.persistence.db import connect, tenant_tx
from tests.api.conftest import Org


def test_the_first_request_provisions_the_user_and_later_requests_reuse_them(client, org_a, database):
    sub = f"newcomer-{uuid.uuid4().hex}"
    token = org_a.signer.token(sub, email="Newcomer@X.test", name="New Comer")
    first = client.get("/me", headers={"Authorization": f"Bearer {token}"})
    second = client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert first.status_code == 200 and first.json()["user_id"] == second.json()["user_id"]
    assert first.json()["email"] == "newcomer@x.test" and first.json()["organisations"] == []
    with psycopg.connect(database["admin"]) as c:
        assert c.execute("SELECT count(*) FROM users WHERE external_subject = %s", (sub,)).fetchone()[0] == 1


def test_me_lists_only_the_callers_own_organisations(client, org_a, org_b):
    body = client.get("/me", headers=org_a.headers("owner")).json()
    assert [(o["name"], o["role"]) for o in body["organisations"]] == [("Org A", "owner")]
    assert body["user_id"] == str(org_a.users["owner"])


def test_the_tenant_is_chosen_from_the_callers_memberships_not_taken_on_trust(client, org_a, org_b):
    owner_a = org_a.headers("owner")
    assert client.get("/stores", headers=owner_a).status_code == 200                       # a single membership needs no header
    wrong = {**owner_a, "X-Tenant-Id": str(org_b.tenant)}
    assert client.get("/stores", headers=wrong).status_code == 403                          # B exists, but A's owner is not in it
    assert client.get("/stores", headers={**owner_a, "X-Tenant-Id": str(uuid.uuid4())}).status_code == 403   # same answer for a tenant that does not exist
    assert client.get("/stores", headers={**owner_a, "X-Tenant-Id": "not-a-uuid"}).status_code == 400


def test_a_user_in_two_organisations_must_say_which(client, org_a, org_b, database):
    shared = org_a.users["manager"]
    with connect(database[provision.APP]) as c, tenant_tx(c, org_b.tenant, org_b.users["owner"]):
        member = c.execute("INSERT INTO memberships (tenant_id, user_id, role) VALUES (%s,%s,'staff') RETURNING id", (org_b.tenant, shared)).fetchone()["id"]
        c.execute("INSERT INTO membership_stores VALUES (%s,%s,%s)", (org_b.tenant, member, org_b.store))
    try:
        headers = org_a.headers("manager")
        assert client.get("/stores", headers=headers).status_code == 400
        in_a = client.get("/stores", headers={**headers, "X-Tenant-Id": str(org_a.tenant)})
        in_b = client.get("/stores", headers={**headers, "X-Tenant-Id": str(org_b.tenant)})
        assert [s["name"] for s in in_a.json()] == ["Store A"] and [s["name"] for s in in_b.json()] == ["Store B"]
        assert client.get("/audit-events", headers={**headers, "X-Tenant-Id": str(org_a.tenant)}).status_code == 200      # manager in A
        assert client.get("/audit-events", headers={**headers, "X-Tenant-Id": str(org_b.tenant)}).status_code == 403      # only staff in B
    finally:
        with connect(database[provision.APP]) as c, tenant_tx(c, org_b.tenant, org_b.users["owner"]):
            c.execute("DELETE FROM membership_stores WHERE membership_id = %s", (member,))
            c.execute("DELETE FROM memberships WHERE id = %s", (member,))


def test_the_store_header_can_only_choose_among_stores_the_member_may_use(client, org_a, org_b):
    headers = org_a.headers("staff", tenant=True)
    assert client.get("/inventory/balances", headers={**headers, "X-Store-Id": str(org_a.store)}).status_code == 200
    assert client.get("/inventory/balances", headers={**headers, "X-Store-Id": str(org_b.store)}).status_code == 403
    assert client.get("/inventory/balances", headers={**headers, "X-Store-Id": str(uuid.uuid4())}).status_code == 403


def test_a_suspended_organisation_is_locked_out_immediately(client, org_a, database):
    with psycopg.connect(database["admin"], autocommit=True) as c:
        c.execute("UPDATE tenants SET status = 'suspended' WHERE id = %s", (org_a.tenant,))
    try:
        assert client.get("/stores", headers=org_a.headers("owner")).status_code == 403
    finally:
        with psycopg.connect(database["admin"], autocommit=True) as c:
            c.execute("UPDATE tenants SET status = 'active' WHERE id = %s", (org_a.tenant,))
    assert client.get("/stores", headers=org_a.headers("owner")).status_code == 200


def test_a_store_that_is_closed_is_no_longer_selectable(client, org_a, database):
    with psycopg.connect(database["admin"], autocommit=True) as c:
        c.execute("UPDATE stores SET status = 'closed' WHERE id = %s", (org_a.store,))
    try:
        assert client.get("/stores", headers=org_a.headers("owner")).json() == []
        assert client.get("/inventory/balances", headers=org_a.headers("owner")).status_code == 400      # no store to work in
    finally:
        with psycopg.connect(database["admin"], autocommit=True) as c:
            c.execute("UPDATE stores SET status = 'active' WHERE id = %s", (org_a.store,))


def test_responses_carry_a_request_id_and_security_headers(client, org_a):
    response = client.get("/stores", headers=org_a.headers("owner"))
    assert len(response.headers["X-Request-Id"]) == 32
    assert response.headers["Cache-Control"] == "no-store" and response.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/health").headers["X-Request-Id"] != response.headers["X-Request-Id"]


def test_the_api_publishes_no_schema_or_docs_pages(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_a_provider_outage_is_a_503_not_a_401(org_a, database):
    from fastapi.testclient import TestClient
    import httpx
    from app.api.jwt_auth import HttpJwks, TokenVerifier
    from app.api.main import create_app
    from app.api.settings import Settings
    from tests.api.conftest import AUDIENCE, ISSUER
    down = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    app = create_app(Settings(database[provision.APP], ISSUER, AUDIENCE), TokenVerifier(ISSUER, AUDIENCE, HttpJwks("https://idp/jwks", client=down)))
    assert TestClient(app, raise_server_exceptions=False).get("/stores", headers=org_a.headers("owner")).status_code == 503
