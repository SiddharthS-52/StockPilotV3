"""Step 3.3: reading the audit trail: find what a request, a person or a thing did, see before and after, and nothing across tenants."""
from __future__ import annotations

import json
import uuid

import pytest

from tests.api.conftest import Org


@pytest.fixture(scope="module")
def org(database, signer):
    return Org(database, signer, "AU" + uuid.uuid4().hex[:4])


@pytest.fixture(scope="module")
def other(database, signer):
    return Org(database, signer, "AV" + uuid.uuid4().hex[:4])


def owner(org, **extra):
    return {**org.headers("owner", tenant=True), **extra}


@pytest.fixture(scope="module")
def activity(client, org):
    """A few real changes under known request ids."""
    invited = client.post("/team/invitations", json={"email": "audit.api@x.test", "role": "staff"}, headers=owner(org, **{"X-Request-Id": "audit-api-invite-01"}))
    assert invited.status_code == 201
    members = {m["email"]: m for m in client.get("/team/members", headers=owner(org)).json()}
    staff = next(m for m in members.values() if m["role"] == "staff")
    assert client.patch(f"/team/members/{staff['membership_id']}", json={"role": "manager"}, headers=owner(org, **{"X-Request-Id": "audit-api-role-0001"})).status_code == 200
    return {"invite": invited.json(), "staff": staff}


def trail(client, org, role="owner", **params):
    response = client.get("/audit-events", headers=org.headers(role, tenant=True), params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_the_list_filters_by_request_thing_person_and_action(client, org, activity):
    by_request = trail(client, org, request_id="audit-api-role-0001")
    assert {e["request_id"] for e in by_request} == {"audit-api-role-0001"} and {e["action"] for e in by_request} == {"team.role_changed", "row.update"}
    staff = activity["staff"]["membership_id"]
    of_thing = trail(client, org, entity_type="memberships", entity_id=staff)
    assert {e["entity_type"] for e in of_thing} == {"memberships"} and {e["entity_id"] for e in of_thing} == {staff} and len(of_thing) >= 2
    by_person = trail(client, org, actor_user_id=str(org.users["owner"]), kind="events")
    assert by_person and {e["actor_user_id"] for e in by_person} == {str(org.users["owner"])} and all(not e["action"].startswith("row.") for e in by_person)
    assert {e["action"] for e in trail(client, org, action="team.invited")} == {"team.invited"}
    assert all(e["action"].startswith("row.") for e in trail(client, org, kind="rows"))
    assert all(not e["action"].startswith("row.") for e in trail(client, org, kind="events"))
    assert trail(client, org, request_id="no-such-request") == [] and trail(client, org, entity_id="no-such-thing") == []


def test_before_and_after_are_shown_on_request_and_every_event_says_what_changed(client, org, activity):
    plain = trail(client, org, request_id="audit-api-role-0001")
    assert all("before" not in e and "after" not in e for e in plain)
    detailed = trail(client, org, request_id="audit-api-role-0001", detail="true")
    row = next(e for e in detailed if e["action"] == "row.update")
    assert (row["before"]["role"], row["after"]["role"], row["changes"]) == ("staff", "manager", ["role"])
    semantic = next(e for e in detailed if e["action"] == "team.role_changed")
    assert semantic["before"] == {"role": "staff"} and semantic["after"] == {"role": "manager"} and semantic["changes"] == ["role"]


def test_one_event_can_be_read_in_full(client, org, activity):
    event = trail(client, org, request_id="audit-api-role-0001", kind="events")[0]
    full = client.get(f"/audit-events/{event['id']}", headers=owner(org)).json()
    assert full["id"] == event["id"] and full["before"] == {"role": "staff"} and full["after"] == {"role": "manager"} and full["request_id"] == "audit-api-role-0001"
    assert client.get("/audit-events/999999999", headers=owner(org)).status_code == 404
    assert client.get("/audit-events/not-a-number", headers=owner(org)).status_code == 422


def test_the_trail_can_be_paged_backwards(client, org, activity):
    first = trail(client, org, limit=3)
    second = trail(client, org, limit=3, before_id=first[-1]["id"])
    assert len(first) == len(second) == 3 and second[0]["id"] < first[-1]["id"]
    ids = [e["id"] for e in first + second]
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == 6


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 501}, {"kind": "everything"}, {"actor_user_id": "not-a-uuid"}, {"before_id": 0}, {"entity_id": "x" * 201},
                                    {"entity_type": "x" * 65}, {"action": "x" * 65}])
def test_bad_filters_are_refused(client, org, params):
    assert client.get("/audit-events", headers=owner(org), params=params).status_code == 422


def test_no_secret_reaches_the_trail(client, org, activity):
    token = activity["invite"]["token"]
    everything = json.dumps(trail(client, org, limit=500, detail="true"))
    assert token not in everything and "token_hash" not in everything


def test_another_organisation_sees_none_of_it(client, org, other, activity):
    mine = trail(client, org, request_id="audit-api-role-0001", kind="events")[0]["id"]
    assert client.get(f"/audit-events/{mine}", headers=owner(other)).status_code == 404
    assert trail(client, other, request_id="audit-api-role-0001") == [] and trail(client, other, entity_id=activity["staff"]["membership_id"]) == []
    assert all(e["id"] != mine for e in trail(client, other, limit=500))
