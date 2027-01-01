"""Inviting people, accepting, changing roles, removing: with the rules that keep an organisation safe."""
from __future__ import annotations

import hashlib
import uuid

import psycopg
import pytest

from app.persistence import provision
from app.persistence.db import connect, tenant_tx
from tests.api.conftest import Org


@pytest.fixture
def org(database, signer):
    """A fresh organisation per test, so invitations and roles never interfere."""
    return Org(database, signer, "T" + uuid.uuid4().hex[:6])


def owner(org):
    return org.headers("owner", tenant=True)


def invite(client, org, email="new.hire@x.test", role="staff", **extra):
    return client.post("/team/invitations", json={"email": email, "role": role, **extra}, headers=owner(org))


def newcomer(signer, email="new.hire@x.test", verified=True, **kw):
    sub = f"hire-{uuid.uuid4().hex}"
    return {"Authorization": f"Bearer {signer.token(sub, email=email, verified=verified, **kw)}"}


def test_an_owner_invites_someone_who_accepts_and_gets_the_invited_role_and_stores(client, org, signer):
    created = invite(client, org, "Pat.Lee@X.test", "manager")
    assert created.status_code == 201
    body = created.json()
    assert body["email"] == "pat.lee@x.test" and len(body["token"]) >= 40 and body["tenant_id"] == str(org.tenant)
    who = newcomer(signer, "pat.lee@x.test")
    accepted = client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": body["token"]}, headers=who)
    assert accepted.status_code == 200 and accepted.json() == {"tenant_id": str(org.tenant), "role": "manager"}
    me = client.get("/me", headers=who).json()
    assert [(o["name"], o["role"]) for o in me["organisations"]] == [(f"Org {org.label}", "manager")]
    assert client.get("/stores", headers=who).json()[0]["name"] == f"Store {org.label}"                 # sees the store they were given
    assert client.get("/audit-events", headers=who).status_code == 200                                     # and manager rights apply at once
    assert client.post("/team/invitations", json={"email": "x@y.test", "role": "staff"}, headers=who).status_code == 403


def test_only_a_hash_of_the_token_is_stored_and_it_works_once(client, org, signer, database):
    body = invite(client, org).json()
    with psycopg.connect(database["admin"]) as c:
        stored = c.execute("SELECT token_hash FROM invitations WHERE id = %s", (body["invitation_id"],)).fetchone()[0]
    assert stored == hashlib.sha256(body["token"].encode()).hexdigest() and body["token"] not in stored
    first = client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": body["token"]}, headers=newcomer(signer))
    again = client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": body["token"]}, headers=newcomer(signer))
    assert first.status_code == 200 and again.status_code == 404                                           # single use


@pytest.mark.parametrize("who,status", [
    (dict(email="someone.else@x.test"), 403),                 # the invitation names another address
    (dict(verified=False), 403),                              # an unverified email proves nothing
])
def test_an_invitation_only_works_for_the_verified_address_it_was_sent_to(client, org, signer, who, status):
    body = invite(client, org).json()
    response = client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": body["token"]}, headers=newcomer(signer, **who))
    assert response.status_code == status
    again = client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": body["token"]}, headers=newcomer(signer))
    assert again.status_code == 200                           # a failed attempt did not burn the invitation


def test_a_token_without_an_email_cannot_accept(client, org, signer):
    body = invite(client, org).json()
    anonymous = {"Authorization": f"Bearer {signer.token('no-email-user')}"}
    assert client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": body["token"]}, headers=anonymous).status_code == 403


def test_expired_unknown_and_foreign_invitations_are_refused(client, org, signer, database):
    body = invite(client, org).json()
    with psycopg.connect(database["admin"], autocommit=True) as c:
        c.execute("UPDATE invitations SET expires_at = now() - interval '1 minute' WHERE id = %s", (body["invitation_id"],))
    who = newcomer(signer)
    assert client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": body["token"]}, headers=who).status_code == 410
    assert client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": "x" * 43}, headers=who).status_code == 404
    other = Org(database, signer, "O" + uuid.uuid4().hex[:6])
    fresh = invite(client, org, "second@x.test").json()
    assert client.post("/invitations/accept", json={"tenant_id": str(other.tenant), "token": fresh["token"]}, headers=newcomer(signer, "second@x.test")).status_code == 404   # right token, wrong organisation
    assert client.post("/invitations/accept", json={"tenant_id": "nope", "token": fresh["token"]}, headers=who).status_code == 422
    assert client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": "short"}, headers=who).status_code == 422


def test_inviting_rules(client, org):
    assert invite(client, org).status_code == 201
    assert invite(client, org).status_code == 409                                      # already pending for that address
    assert invite(client, org, "not-an-email").status_code == 422
    assert invite(client, org, "boss@x.test", "owner").status_code == 422              # promote after joining instead
    assert invite(client, org, "a@b.test", "wizard").status_code == 422
    assert invite(client, org, "c@d.test", "staff", store_ids=[str(uuid.uuid4())]).status_code == 422     # a store that is not theirs


def test_the_invited_person_can_be_limited_to_chosen_stores(client, org, signer, database):
    with psycopg.connect(database["admin"], autocommit=True) as c:          # adding a store is an operator action for now
        second = c.execute("INSERT INTO stores (tenant_id, name, timezone, currency) VALUES (%s,'Second','America/Toronto','CAD') RETURNING id", (org.tenant,)).fetchone()[0]
        owner_member = c.execute("SELECT id FROM memberships WHERE tenant_id = %s AND role = 'owner'", (org.tenant,)).fetchone()[0]
        c.execute("INSERT INTO membership_stores VALUES (%s,%s,%s)", (org.tenant, owner_member, second))
    body = invite(client, org, "limited@x.test", store_ids=[str(second)]).json()
    who = newcomer(signer, "limited@x.test")
    client.post("/invitations/accept", json={"tenant_id": body["tenant_id"], "token": body["token"]}, headers=who)
    assert [s["name"] for s in client.get("/stores", headers=who).json()] == ["Second"]
    assert client.get("/inventory/balances", headers={**who, "X-Store-Id": str(org.store)}).status_code == 403


def test_the_team_list_shows_names_roles_and_stores_to_owners_and_managers(client, org):
    members = client.get("/team/members", headers=org.headers("manager", tenant=True)).json()
    assert {(m["role"], m["name"]) for m in members} == {("owner", f"owner {org.label}"), ("manager", f"manager {org.label}"), ("staff", f"staff {org.label}")}
    assert all(m["store_ids"] == [str(org.store)] for m in members)
    assert client.get("/team/members", headers=org.headers("staff", tenant=True)).status_code == 403


def test_roles_can_be_changed_and_members_removed_with_an_audit_trail(client, org):
    members = {m["role"]: m for m in client.get("/team/members", headers=owner(org)).json()}
    staff_id = members["staff"]["membership_id"]
    assert client.patch(f"/team/members/{staff_id}", json={"role": "manager"}, headers=owner(org)).json() == {"membership_id": staff_id, "role": "manager"}
    assert client.get("/audit-events", headers=org.headers("staff", tenant=True)).status_code == 200      # now a manager
    assert client.delete(f"/team/members/{staff_id}", headers=owner(org)).status_code == 204
    assert client.get("/audit-events", headers=org.headers("staff", tenant=True)).status_code == 403      # no longer a member
    actions = [e["action"] for e in client.get("/audit-events", headers=owner(org), params={"kind": "events"}).json()]
    assert actions[:2] == ["team.removed", "team.role_changed"]
    changes = client.get("/audit-events", headers=owner(org), params={"kind": "rows", "entity_type": "memberships", "entity_id": staff_id, "detail": "true"}).json()
    assert [c["action"] for c in changes] == ["row.delete", "row.update", "row.insert"]                        # the database's own record: joined, promoted, removed
    assert (changes[1]["before"]["role"], changes[1]["after"]["role"], changes[1]["changes"]) == ("staff", "manager", ["role"])
    assert changes[0]["before"]["role"] == "manager" and changes[0]["after"] is None and {c["actor_user_id"] for c in changes[:2]} == {str(org.users["owner"])}
    assert client.patch(f"/team/members/{staff_id}", json={"role": "staff"}, headers=owner(org)).status_code == 404
    assert client.patch(f"/team/members/{uuid.uuid4()}", json={"role": "wizard"}, headers=owner(org)).status_code == 422


def test_an_organisation_always_keeps_at_least_one_owner(client, org):
    members = {m["role"]: m for m in client.get("/team/members", headers=owner(org)).json()}
    owner_id = members["owner"]["membership_id"]
    assert client.patch(f"/team/members/{owner_id}", json={"role": "manager"}, headers=owner(org)).status_code == 409
    assert client.delete(f"/team/members/{owner_id}", headers=owner(org)).status_code == 409
    second = members["manager"]["membership_id"]
    assert client.patch(f"/team/members/{second}", json={"role": "owner"}, headers=owner(org)).status_code == 200      # promote a second owner
    assert client.patch(f"/team/members/{owner_id}", json={"role": "manager"}, headers=owner(org)).status_code == 200  # now the first may step down
    roles = sorted(m["role"] for m in client.get("/team/members", headers=org.headers("manager", tenant=True)).json())
    assert roles == ["manager", "owner", "staff"]                                                                          # the promoted one is the owner now


def test_one_organisations_owner_cannot_manage_anothers_team(client, org, signer, database):
    other = Org(database, signer, "X" + uuid.uuid4().hex[:6])
    mine = {m["role"]: m["membership_id"] for m in client.get("/team/members", headers=owner(org)).json()}
    foreign = {"Authorization": org.headers("owner")["Authorization"], "X-Tenant-Id": str(other.tenant)}
    assert client.get("/team/members", headers=foreign).status_code == 403
    attack = other.headers("owner", tenant=True)                                       # a real owner, of the WRONG organisation
    assert client.patch(f"/team/members/{mine['staff']}", json={"role": "owner"}, headers=attack).status_code == 404
    assert client.delete(f"/team/members/{mine['manager']}", headers=attack).status_code == 404
    assert len(client.get("/team/members", headers=owner(org)).json()) == 3
