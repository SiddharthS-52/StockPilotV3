"""Step 2.7 through the API: a failed job is visible, explains itself, and can be sent back; the scheduler endpoint is secret-guarded."""
from __future__ import annotations

import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.api.settings import Settings
from app.persistence import provision
from app.persistence.jobs import enqueue
from tests.api.conftest import AUDIENCE, ISSUER, Org

SECRET = "cron-secret-for-tests"
KIND = f"api.test.{uuid.uuid4().hex[:8]}"
MODE = {"fail": True}


def handler(conn, ctx):
    if MODE["fail"]:
        raise RuntimeError("supplier file could not be read")
    return {"ok": True, "attempt": ctx.attempt}


@pytest.fixture(scope="module")
def org(database, signer):
    return Org(database, signer, "K")


@pytest.fixture(scope="module")
def other(database, signer):
    return Org(database, signer, "L")


@pytest.fixture(scope="module")
def api(database, verifier):
    settings = Settings(database[provision.APP], ISSUER, AUDIENCE, worker_database_url=database[provision.WORKER], cron_secret=SECRET)
    return TestClient(create_app(settings, verifier, job_handlers={KIND: handler}), raise_server_exceptions=False)


def headers(org, role="manager"):
    return org.headers(role, tenant=True, store=True)


def queue(database, org, **kw):
    with psycopg.connect(database[provision.APP], row_factory=psycopg.rows.dict_row, autocommit=True) as c:
        return enqueue(c, org.tenant, kw.pop("kind", KIND), kw.pop("payload", {"n": 1}), user_id=org.users["owner"], **kw).job_id


def drain(api, token=SECRET, **params):
    return api.get("/internal/jobs/drain", headers={"Authorization": f"Bearer {token}"}, params=params)


def test_a_failed_job_is_visible_explains_itself_and_can_be_sent_back(api, org, database):
    MODE["fail"] = True
    job = queue(database, org, max_attempts=2, payload={"supplier": "S1"})
    first = drain(api).json()
    assert first["claimed"] >= 1
    pending = api.get(f"/jobs/{job}", headers=headers(org)).json()
    assert pending["status"] == "queued" and pending["attempts"] == 1 and pending["last_error"] == "RuntimeError: supplier file could not be read"
    with psycopg.connect(database["admin"], autocommit=True) as admin:                                 # waiting out the real backoff is not needed
        admin.execute("UPDATE jobs SET run_after = now() WHERE id = %s", (job,))
    assert drain(api).json()["dead"] >= 1

    dead = api.get("/jobs", headers=headers(org), params={"status": "dead", "kind": KIND}).json()
    assert [j["id"] for j in dead] == [job] and dead[0]["attempts"] == 2 and "supplier file" in dead[0]["last_error"] and dead[0]["retry_count"] == 0
    detail = api.get(f"/jobs/{job}", headers=headers(org)).json()
    assert detail["payload"] == {"supplier": "S1"} and [e["outcome"] for e in detail["attempt_log"]] == ["error", "dead"]

    MODE["fail"] = False                                                                               # the cause is fixed; a person retries
    assert api.post(f"/jobs/{job}/retry", headers=headers(org)).json() == {"id": job, "status": "queued"}
    assert api.post(f"/jobs/{job}/retry", headers=headers(org)).status_code == 409                       # no longer dead
    assert drain(api).json()["done"] >= 1
    done = api.get(f"/jobs/{job}", headers=headers(org)).json()
    assert done["status"] == "done" and done["result"] == {"ok": True, "attempt": 1} and done["retry_count"] == 1 and len(done["attempt_log"]) == 3
    events = api.get("/audit-events", headers=headers(org, "owner"), params={"limit": 50}).json()
    assert any(e["action"] == "job.retried" and e["entity_id"] == str(job) for e in events)


def test_the_list_can_be_filtered_and_paged(api, org, database):
    ids = [queue(database, org, kind="api.other", payload={}) for _ in range(3)]
    rows = api.get("/jobs", headers=headers(org), params={"kind": "api.other", "limit": 2}).json()
    assert [r["id"] for r in rows] == sorted(ids, reverse=True)[:2]
    assert [r["id"] for r in api.get("/jobs", headers=headers(org), params={"kind": "api.other", "limit": 2, "offset": 2}).json()] == [min(ids)]
    assert {r["status"] for r in api.get("/jobs", headers=headers(org), params={"status": "queued", "kind": "api.other"}).json()} == {"queued"}
    for params in ({"status": "stuck"}, {"limit": 0}, {"limit": 500}, {"offset": -1}):
        assert api.get("/jobs", headers=headers(org), params=params).status_code == 422
    assert set(api.get("/jobs", headers=headers(org)).json()[0]) >= {"id", "kind", "status", "attempts", "last_error", "retry_count"}
    assert "payload" not in api.get("/jobs", headers=headers(org)).json()[0]                          # the list is a summary


def test_retrying_what_does_not_exist_or_is_not_dead_is_refused(api, org, database):
    assert api.post("/jobs/999999999/retry", headers=headers(org)).status_code == 404
    assert api.get("/jobs/999999999", headers=headers(org)).status_code == 404
    queued = queue(database, org, kind="api.other")
    assert api.post(f"/jobs/{queued}/retry", headers=headers(org)).status_code == 409
    assert api.get("/jobs/abc", headers=headers(org)).status_code == 422


def test_another_organisation_sees_and_touches_none_of_it(api, org, other, database):
    job = queue(database, org, kind="api.other")
    assert api.get(f"/jobs/{job}", headers=headers(other)).status_code == 404
    assert api.post(f"/jobs/{job}/retry", headers=headers(other)).status_code == 404
    assert all(r["id"] != job for r in api.get("/jobs", headers=headers(other)).json())
    attacker = {**other.headers("owner"), "X-Tenant-Id": str(org.tenant)}
    assert api.get("/jobs", headers=attacker).status_code == 403


def test_a_store_job_is_hidden_from_people_without_that_store(api, org, database):
    with psycopg.connect(database["admin"], autocommit=True) as admin:
        second = admin.execute("INSERT INTO stores (tenant_id, name, timezone, currency) VALUES (%s,'Second','America/Toronto','CAD') RETURNING id", (org.tenant,)).fetchone()[0]
    job = queue(database, org, kind="api.other", store_id=str(second))
    assert api.get(f"/jobs/{job}", headers=headers(org)).status_code == 404
    assert api.post(f"/jobs/{job}/retry", headers=headers(org)).status_code == 404
    assert all(r["id"] != job for r in api.get("/jobs", headers=headers(org)).json())


# ---------------------------------------------------------------- the scheduler endpoint

@pytest.mark.parametrize("header", [None, "", "Bearer", "Bearer wrong", f"Basic {SECRET}", f"bearer  {SECRET}", SECRET])
def test_the_drain_endpoint_refuses_everything_but_the_exact_secret(api, header):
    response = api.get("/internal/jobs/drain", headers={"Authorization": header} if header is not None else {})
    assert response.status_code == 401


def test_a_person_s_token_does_not_open_the_drain_endpoint(api, org):
    assert api.get("/internal/jobs/drain", headers=headers(org, "owner")).status_code == 401


def test_the_drain_endpoint_is_off_until_it_is_configured(database, verifier):
    for settings in (Settings(database[provision.APP], ISSUER, AUDIENCE), Settings(database[provision.APP], ISSUER, AUDIENCE, cron_secret=SECRET),
                     Settings(database[provision.APP], ISSUER, AUDIENCE, worker_database_url=database[provision.WORKER])):
        bare = TestClient(create_app(settings, verifier), raise_server_exceptions=False)
        assert bare.get("/internal/jobs/drain", headers={"Authorization": f"Bearer {SECRET}"}).status_code == 503


def test_the_drain_endpoint_validates_its_limits(api):
    for params in ({"limit": 0}, {"limit": 51}, {"budget": 0}, {"budget": 500}):
        assert drain(api, **params).status_code == 422
    assert set(drain(api, limit=1, budget=1).json()) == {"claimed", "done", "retried", "dead", "lost"}
