"""Step 2.10: a failure can be traced to a tenant and a request, through the response, the logs, the audit trail, the jobs and the error tracker."""
from __future__ import annotations

import json
import logging

import psycopg
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from app.api.deps import PermissionRequired, Principal
from app.api.main import create_app
from app.api.settings import Settings
from app.domain.permissions import Permission
from app.observability import bind, reset, set_reporter, start
from app.persistence import provision
from app.persistence.jobs import enqueue, run_batch
from tests.api.conftest import AUDIENCE, ISSUER, STORE_NOW, Org
from tests.support.logs import capture_logs


class Tracker:
    """Stands in for the error tracker: records what would have been sent."""

    def __init__(self):
        self.captured = []

    def capture(self, exc, **fields):
        self.captured.append((exc, fields))
        return "evt"


@pytest.fixture
def tracker():
    t = Tracker()
    set_reporter(t)
    yield t
    set_reporter(None)


@pytest.fixture(scope="module")
def org(database, signer):
    return Org(database, signer, "T")


@pytest.fixture(scope="module")
def other(database, signer):
    return Org(database, signer, "U")


@pytest.fixture(scope="module")
def app(database, verifier, tmp_path_factory):
    from app.persistence.storage import LocalDirectoryStorage
    settings = Settings(database[provision.APP], ISSUER, AUDIENCE, worker_database_url=database[provision.WORKER], cron_secret="cron-secret-for-tests")
    application = create_app(settings, verifier, storage=LocalDirectoryStorage(tmp_path_factory.mktemp("blobs")), now_fn=STORE_NOW)

    @application.get("/boom")                                           # a route that fails after the caller is authenticated
    def boom(principal: Principal = Depends(PermissionRequired(Permission.INVENTORY_READ))):
        raise RuntimeError("the supplier feed broke, password=hunter22, contact pat@example.com")

    return application


@pytest.fixture(scope="module")
def api(app):
    return TestClient(app, raise_server_exceptions=False)


def hdr(org, role="manager", **extra):
    return {**org.headers(role, tenant=True, store=True), **extra}


def access_lines(lines):
    return [line for line in lines if line["message"] == "request"]


def ours(lines):
    """The application's own lines (the test client's HTTP library logs too, and shows URLs a real server would not)."""
    return [line for line in lines if line["logger"].startswith("stockpilot")]


# ---------------------------------------------------------------- the request id

def test_every_response_carries_a_request_id_and_a_plain_caller_id_is_kept(api, org):
    generated = api.get("/inventory/balances", headers=hdr(org)).headers["X-Request-Id"]
    assert len(generated) == 32 and api.get("/health").headers["X-Request-Id"] != generated
    assert api.get("/inventory/balances", headers=hdr(org, **{"X-Request-Id": "trace-1234.abcd"})).headers["X-Request-Id"] == "trace-1234.abcd"
    for bad in ("short", "has space in it", "x" * 65, "semi;colon-aaaaaaaa", "new\tline-aaaaaaaa"):
        got = api.get("/health", headers={"X-Request-Id": bad}).headers["X-Request-Id"]
        assert got != bad and len(got) == 32                              # a caller cannot inject anything into the logs through it


# ---------------------------------------------------------------- the access log

def test_an_authenticated_request_is_logged_with_its_tenant_user_store_and_request(api, org):
    with capture_logs() as lines:
        response = api.get("/inventory/balances", headers=hdr(org, "staff", **{"X-Request-Id": "trace-aaaa-0001"}), params={"limit": 5, "secret": "q"})
    [line] = access_lines(lines)
    assert line["request_id"] == "trace-aaaa-0001" == response.headers["X-Request-Id"]
    assert (line["tenant_id"], line["store_id"], line["role"]) == (str(org.tenant), str(org.store), "staff") and line["user_id"] == str(org.users["staff"])
    assert (line["method"], line["route"], line["status"], line["level"]) == ("GET", "/inventory/balances", 200, "INFO") and line["duration_ms"] >= 0


def test_the_log_never_holds_tokens_emails_queries_or_raw_paths(api, org):
    with capture_logs() as lines:
        api.get("/inventory/balances", headers=hdr(org), params={"limit": 5, "secret": "s3cret-query"})
        api.get("/jobs/123456789", headers=hdr(org))
        api.get("/no/such/place/with-an-id-1234")
    text = json.dumps(ours(lines))
    token = hdr(org)["Authorization"].split()[1]
    assert token not in text and org.emails["manager"] not in text and "s3cret-query" not in text and "123456789" not in text and "with-an-id-1234" not in text
    assert {line["route"] for line in access_lines(lines)} == {"/inventory/balances", "/jobs/{job_id}", "unmatched"}


def test_refusals_are_logged_with_who_was_refused_and_why(api, org, signer):
    with capture_logs() as lines:
        api.get("/jobs", headers=hdr(org, "staff"))                                                     # a known person, not allowed
        api.get("/inventory/balances")                                                                   # nobody
        api.get("/inventory/balances", headers={"Authorization": "Bearer garbage"})
    staff, nobody, garbage = access_lines(lines)
    assert staff["status"] == 403 and staff["tenant_id"] == str(org.tenant) and staff["role"] == "staff"
    assert nobody["status"] == 401 and "tenant_id" not in nobody
    assert garbage["status"] == 401 and garbage["auth_failure"]


def test_health_and_readiness_probes_do_not_fill_the_log(api):
    with capture_logs(logging.INFO) as lines:
        for _ in range(3):
            api.get("/health")
            api.get("/ready")
    assert access_lines(lines) == []
    with capture_logs(logging.DEBUG) as lines:
        api.get("/health")
    assert [line["level"] for line in access_lines(lines)] == ["DEBUG"]


# ---------------------------------------------------------------- failures

def test_an_unexpected_failure_answers_safely_and_is_logged_and_reported_with_tenant_and_request(api, org, tracker):
    with capture_logs() as lines:
        response = api.get("/boom", headers=hdr(org, "staff", **{"X-Request-Id": "trace-boom-0001"}))
    assert response.status_code == 500 and response.json() == {"detail": "internal error", "request_id": "trace-boom-0001"}
    assert response.headers["X-Request-Id"] == "trace-boom-0001" and response.headers["X-Content-Type-Options"] == "nosniff"
    assert "hunter22" not in response.text and "RuntimeError" not in response.text and "Traceback" not in response.text
    [error] = [line for line in lines if line["message"] == "unhandled error"]
    assert (error["level"], error["request_id"], error["tenant_id"], error["user_id"]) == ("ERROR", "trace-boom-0001", str(org.tenant), str(org.users["staff"]))
    assert error["route"] == "/boom" and error["error"]["type"] == "RuntimeError" and "in boom" in error["error"]["stack"]
    assert "hunter22" not in json.dumps(lines) and "pat@example.com" not in json.dumps(lines)
    [access] = access_lines(lines)
    assert access["status"] == 500 and access["level"] == "WARNING"
    [(exc, fields)] = tracker.captured
    assert isinstance(exc, RuntimeError) and fields["tenant_id"] == str(org.tenant) and fields["request_id"] == "trace-boom-0001" and fields["route"] == "/boom"


def test_ordinary_refusals_and_client_errors_are_not_reported_as_errors(api, org, tracker):
    api.get("/jobs", headers=hdr(org, "staff"))
    api.get("/jobs/999999999", headers=hdr(org))
    api.get("/inventory/balances")
    api.post("/imports/sales", content=b"", headers=hdr(org))
    assert tracker.captured == []


def test_a_broken_tracker_does_not_turn_a_failure_into_a_different_one(api, org):
    class Broken:
        def capture(self, exc, **fields):
            raise ZeroDivisionError

    set_reporter(Broken())
    try:
        assert api.get("/boom", headers=hdr(org)).status_code == 500
    finally:
        set_reporter(None)


def test_configured_secrets_never_reach_the_log_even_inside_an_error_message(database, verifier, org):
    application = create_app(Settings(database[provision.APP], ISSUER, AUDIENCE, cron_secret="a-very-secret-cron-value"), verifier)

    @application.get("/leak")
    def leak(principal: Principal = Depends(PermissionRequired(Permission.INVENTORY_READ))):
        raise RuntimeError("connection string was a-very-secret-cron-value, ok?")

    with capture_logs() as lines:
        TestClient(application, raise_server_exceptions=False).get("/leak", headers=hdr(org))
    assert "a-very-secret-cron-value" not in json.dumps(lines) and "[redacted]" in json.dumps(lines)


# ---------------------------------------------------------------- following a request through the system

def test_what_a_request_did_can_be_found_in_the_audit_trail_by_its_id(api, org):
    response = api.post("/imports/sales", content=b"date,sku,units_sold,unit_price\n2026-10-24,MILK,1,5.00\n",
                        headers=hdr(org, "owner", **{"Content-Type": "text/csv", "X-Request-Id": "trace-import-0001"}))
    assert response.status_code == 200 and response.headers["X-Request-Id"] == "trace-import-0001"
    found = api.get("/audit-events", headers=hdr(org, "owner"), params={"request_id": "trace-import-0001", "kind": "events"}).json()
    assert [e["action"] for e in found] == ["import.posted"] and {e["request_id"] for e in found} == {"trace-import-0001"}
    assert api.get("/audit-events", headers=hdr(org, "owner"), params={"request_id": "no-such-request"}).json() == []
    assert api.get("/audit-events", headers=hdr(org, "owner"), params={"request_id": "x" * 65}).status_code == 422


def test_the_import_log_line_carries_the_request_and_tenant(api, org):
    with capture_logs() as lines:
        api.post("/imports/sales", content=b"date,sku,units_sold,unit_price\n2026-10-24,MILK,1,5.00\n",
                 headers=hdr(org, "owner", **{"Content-Type": "text/csv", "X-Request-Id": "trace-import-0002"}))
        api.post("/imports/sales", content=b"not a sales file", headers=hdr(org, "owner", **{"Content-Type": "text/csv", "X-Request-Id": "trace-import-0003"}))
    posted = next(line for line in lines if line["message"] == "import posted")
    rejected = next(line for line in lines if line["message"] == "import rejected")
    assert (posted["request_id"], posted["tenant_id"], posted["kind"], posted["level"]) == ("trace-import-0002", str(org.tenant), "sales", "INFO") and "created" in posted
    assert (rejected["request_id"], rejected["tenant_id"], rejected["level"]) == ("trace-import-0003", str(org.tenant), "WARNING")


def test_a_job_failure_leads_back_to_the_request_that_queued_it(api, org, database, tracker):
    kind = "trace.job"
    token = start(request_id="trace-queue-0001")                                   # as inside the request that queues it
    with psycopg.connect(database[provision.APP], autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        job = enqueue(conn, org.tenant, kind, {"n": 1}, user_id=org.users["owner"], max_attempts=1).job_id
    reset(token)
    with capture_logs() as lines, psycopg.connect(database[provision.WORKER], autocommit=True, row_factory=psycopg.rows.dict_row) as worker:
        run_batch(worker, {kind: lambda c, x: (_ for _ in ()).throw(RuntimeError("feed unreachable"))}, backoff_base_seconds=0, backoff_cap_seconds=0)
    dead = next(line for line in lines if line["message"] == "job dead-lettered")
    assert dead["job_id"] == job and dead["job_kind"] == kind and dead["tenant_id"] == str(org.tenant) and dead["origin_request_id"] == "trace-queue-0001"
    assert dead["level"] == "ERROR" and dead["error"]["type"] == "RuntimeError"
    [(exc, fields)] = tracker.captured
    assert fields["tenant_id"] == str(org.tenant) and fields["job_id"] == job and fields["origin_request_id"] == "trace-queue-0001"
    detail = api.get(f"/jobs/{job}", headers=hdr(org)).json()
    assert detail["request_id"] == "trace-queue-0001" and detail["status"] == "dead"


def test_job_logs_cover_queued_done_retry_and_lost(org, database):
    kind = "trace.flow"
    with capture_logs() as lines:
        with psycopg.connect(database[provision.APP], autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
            token = start(request_id="trace-queue-0002")
            ok = enqueue(conn, org.tenant, kind, {}, user_id=org.users["owner"]).job_id
            flaky = enqueue(conn, org.tenant, kind, {"fail": True}, user_id=org.users["owner"], max_attempts=3).job_id
            reset(token)
        with psycopg.connect(database[provision.WORKER], autocommit=True, row_factory=psycopg.rows.dict_row) as worker:
            run_batch(worker, {kind: lambda c, x: (_ for _ in ()).throw(RuntimeError("later")) if x.payload.get("fail") else {"ok": 1}},
                      backoff_base_seconds=0, backoff_cap_seconds=0)
    by_message = {}
    for line in lines:
        by_message.setdefault(line["message"], []).append(line)
    assert {q["job_id"] for q in by_message["job queued"]} == {ok, flaky} and all(q["request_id"] == "trace-queue-0002" for q in by_message["job queued"])
    [done] = by_message["job done"]
    assert done["level"] == "INFO" and done["job_id"] == ok and done["attempt"] == 1 and done["tenant_id"] == str(org.tenant) and done["origin_request_id"] == "trace-queue-0002"
    [retry] = by_message["job failed, will retry"]
    assert retry["job_id"] == flaky and retry["level"] == "WARNING" and "later" in retry["reason"]
