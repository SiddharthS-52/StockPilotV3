"""Step 3.1: the API serves the engine's own output, kept as immutable snapshots, and the same data is the same snapshot.

Acceptance: API output equals engine output (and, for a migrated V2 store, V2's own engine output).
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.api.main import create_app
from app.api.settings import Settings
from app.domain import engine
from app.domain.permissions import Role
from app.persistence import provision
from app.persistence.analysis_store import read_table
from app.persistence.db import connect, tenant_tx
from app.persistence.engine_loader import load_engine_store
from app.persistence.job_handlers import DEFAULT_HANDLERS
from app.persistence.jobs import run_batch
from app.persistence.storage import LocalDirectoryStorage
from app.persistence.v2_migration import MigrationContext, migrate_v2
from app.services.analysis import TABLES, frame_from_payload, jsonable, table_payload
from tests.api.conftest import AUDIENCE, ISSUER, Org
from tests.db.test_v2_migration import assert_same_report, canonical
from tests.support.legacy import legacy_logic, legacy_store
from tests.support.logs import capture_logs
from tests.support.neutral import neutralize_report
from tests.support.scenarios import worked_store

NOW = lambda: datetime(2026, 10, 25, 15, 0, tzinfo=timezone.utc)          # 11:00 in Toronto on 2026-10-25, the last day of the worked store
KIND_OF = {"reorder": "order_lines", "markdown": "markdowns", "price": "margins", "count": "counts", "silent_check": "silent", "data_issue": "issues"}


class BareOrg(Org):
    """An organisation with an owner, a manager and a staff member and an EMPTY store."""

    def __init__(self, database, signer, label):
        self.label, self.signer, self.database = label, signer, database
        self.subjects = {role: f"sub-{label}-{role}-{uuid.uuid4().hex[:6]}" for role in ("owner", "manager", "staff")}
        self.emails = {role: f"{role}.{label.lower()}@x.test" for role in self.subjects}
        with connect(database[provision.APP]) as c:
            self.users = {role: c.execute("SELECT app_provision_user(%s, %s, %s) AS id", (self.subjects[role], self.emails[role], role)).fetchone()["id"] for role in self.subjects}
            self.tenant = c.execute("SELECT app_create_tenant(%s, %s, %s, 'America/Toronto', 'CAD') AS id", (self.users["owner"], f"Org {label}", f"Store {label}")).fetchone()["id"]
            with tenant_tx(c, self.tenant, self.users["owner"]):
                self.store = c.execute("SELECT id FROM stores").fetchone()["id"]
                for role in ("manager", "staff"):
                    member = c.execute("INSERT INTO memberships (tenant_id, user_id, role) VALUES (%s,%s,%s) RETURNING id", (self.tenant, self.users[role], role)).fetchone()["id"]
                    c.execute("INSERT INTO membership_stores VALUES (%s,%s,%s)", (self.tenant, member, self.store))


@pytest.fixture(scope="module")
def v2(tmp_path_factory):
    path = tmp_path_factory.mktemp("v2") / "v2.sqlite3"
    return path, worked_store(path, seed=1)


@pytest.fixture(scope="module")
def org(database, signer, v2):
    o = BareOrg(database, signer, "A1")
    with connect(database[provision.APP]) as c:
        migrate_v2(c, MigrationContext(str(o.tenant), str(o.store), str(o.users["owner"]), Role.OWNER), v2[0])
    return o


@pytest.fixture(scope="module")
def empty(database, signer):
    return BareOrg(database, signer, "A2")


@pytest.fixture(scope="module")
def other(database, signer, v2):
    o = BareOrg(database, signer, "A3")
    with connect(database[provision.APP]) as c:
        migrate_v2(c, MigrationContext(str(o.tenant), str(o.store), str(o.users["owner"]), Role.OWNER), v2[0])
    return o


@pytest.fixture(scope="module")
def api(database, verifier, tmp_path_factory):
    settings = Settings(database[provision.APP], ISSUER, AUDIENCE, worker_database_url=database[provision.WORKER], cron_secret="cron-secret-for-tests")
    app = create_app(settings, verifier, storage=LocalDirectoryStorage(tmp_path_factory.mktemp("blobs")), now_fn=NOW)
    return TestClient(app, raise_server_exceptions=False)


def hdr(org, role="manager", **extra):
    return {**org.headers(role, tenant=True, store=True), **extra}


def start(api, org, role="manager", **body):
    return api.post("/analysis/runs", json=body, headers=hdr(org, role))


def all_rows(api, org, name, run="latest", role="manager"):
    rows, offset = [], 0
    while True:
        page = api.get(f"/analysis/runs/{run}/tables/{name}", headers=hdr(org, role), params={"limit": 1000, "offset": offset}).json()
        rows += page["rows"]
        offset += 1000
        if offset >= page["total"]:
            return page["columns"], rows, page["total"]


def engine_report(database, org, **kw):
    with connect(database[provision.APP]) as c:
        store = load_engine_store(c, str(org.tenant), str(org.store), str(org.users["owner"]))
    return engine.analyze(store, kw.get("as_of", v2_last), kw.get("hour", 11), kw.get("minute", 0))


v2_last = None


@pytest.fixture(scope="module", autouse=True)
def remember_last_day(v2):
    global v2_last
    v2_last = v2[1]


# ---------------------------------------------------------------- the acceptance criterion

def test_every_table_the_api_serves_is_exactly_what_the_engine_computed(api, org, database):
    created = start(api, org)
    assert created.status_code == 201 and created.json()["reused"] is False
    report = engine_report(database, org)
    for name in TABLES:
        columns, rows, total = all_rows(api, org, name)
        expected = table_payload(report[name])
        assert columns == expected["columns"] and total == len(expected["rows"]), name
        assert total > 0 or name == "counts", f"{name} would be compared empty against empty"        # today's count quota is already used up in this store
        assert rows == [dict(zip(expected["columns"], r)) for r in expected["rows"]], name
    run = created.json()["run"]
    assert run["summary"] == jsonable(report["summary"]) and run["quality"] == jsonable(report["quality"]) and run["sku_count"] == 50
    assert (run["as_of"], run["now_hour"], run["now_minute"]) == (v2_last.isoformat(), 11, 0)


def test_the_stored_snapshot_is_also_what_v2s_own_engine_computes(api, org, database, v2):
    run = start(api, org).json()["run"]
    oracle = neutralize_report(legacy_logic.analyze(legacy_store.load(v2[0]), v2_last, now_hour=11, now_minute=0))
    with connect(database[provision.APP]) as c, tenant_tx(c, str(org.tenant), str(org.users["owner"])):
        stored = {name: frame_from_payload(read_table(c, str(org.store), run["id"], name)) for name in TABLES}
    assert_same_report(canonical({n: oracle[n] for n in TABLES}), canonical(stored))
    assert run["summary"] == jsonable(oracle["summary"]) and run["quality"] == jsonable(oracle["quality"])


def test_recommendations_are_the_engines_rows_as_advice(api, org, database):
    report = engine_report(database, org)
    listed = api.get("/planning/recommendations", headers=hdr(org), params={"limit": 500}).json()
    assert listed["total"] == sum(len(report[t]) for t in KIND_OF.values()) > 50
    by_kind = {}
    for item in listed["items"]:
        by_kind.setdefault(item["kind"], []).append(item)
    for kind, table in KIND_OF.items():
        assert len(by_kind.get(kind, [])) == len(report[table]), kind
    assert [i["kind"] for i in listed["items"]] == sorted((i["kind"] for i in listed["items"]), key=list(KIND_OF).index)
    order = next(i for i in by_kind["reorder"])
    detail = api.get(f"/planning/recommendations/{order['id']}", headers=hdr(org)).json()
    row = report["order_lines"][(report["order_lines"].sku == order["sku"]) & (report["order_lines"].supplier_id == order["supplier_id"])].iloc[0]
    assert detail["payload"] == jsonable(row.to_dict()) and detail["run_id"] == listed["run"]["id"] and detail["title"].startswith("Order ")


def test_recommendations_can_be_filtered_and_paged(api, org):
    only = api.get("/planning/recommendations", headers=hdr(org), params={"kind": "markdown", "limit": 5}).json()
    assert {i["kind"] for i in only["items"]} == {"markdown"} and len(only["items"]) == 5 and only["total"] > 5
    second = api.get("/planning/recommendations", headers=hdr(org), params={"kind": "markdown", "limit": 5, "offset": 5}).json()
    assert not {i["id"] for i in only["items"]} & {i["id"] for i in second["items"]}
    assert [i["priority"] for i in only["items"]] == sorted((i["priority"] for i in only["items"]), reverse=True)
    for params in ({"kind": "nonsense"}, {"limit": 0}, {"limit": 501}, {"offset": -1}):
        assert api.get("/planning/recommendations", headers=hdr(org), params=params).status_code == 422
    assert api.get(f"/planning/recommendations/{uuid.uuid4()}", headers=hdr(org)).status_code == 404
    assert api.get("/planning/recommendations/not-a-uuid", headers=hdr(org)).status_code == 422


# ---------------------------------------------------------------- the same data is the same snapshot

def test_asking_again_with_nothing_changed_returns_the_same_snapshot_and_adds_nothing(api, org, database):
    first = start(api, org).json()["run"]["id"]
    with psycopg.connect(database["admin"]) as admin:
        before = admin.execute("SELECT (SELECT count(*) FROM analysis_runs WHERE store_id = %s), (SELECT count(*) FROM recommendations WHERE store_id = %s), "
                               "(SELECT count(*) FROM audit_events WHERE store_id = %s AND action = 'analysis.run')", (org.store,) * 3).fetchone()
    again = start(api, org)
    assert again.status_code == 200 and again.json()["reused"] is True and again.json()["run"]["id"] == first
    with psycopg.connect(database["admin"]) as admin:
        assert admin.execute("SELECT (SELECT count(*) FROM analysis_runs WHERE store_id = %s), (SELECT count(*) FROM recommendations WHERE store_id = %s), "
                             "(SELECT count(*) FROM audit_events WHERE store_id = %s AND action = 'analysis.run')", (org.store,) * 3).fetchone() == before


def test_new_data_makes_a_new_snapshot_and_the_old_one_stays_exactly_as_it_was(api, org, database):
    old = start(api, org).json()["run"]
    old_skus = all_rows(api, org, "skus", old["id"])
    old_recs = api.get("/planning/recommendations", headers=hdr(org), params={"limit": 500}).json()
    sku = next(r["sku"] for r in old_skus[1])
    received = api.post("/imports/receipts", content=f"date,sku,units_received,unit_cost\n{v2_last},{sku},7,1.25\n".encode(),
                        headers=hdr(org, "owner", **{"Content-Type": "text/csv"}))
    assert received.status_code == 200, received.text
    new = start(api, org)
    assert new.status_code == 201 and new.json()["run"]["id"] != old["id"] and new.json()["run"]["input_fingerprint"] != old["input_fingerprint"]
    assert api.get("/analysis/runs/latest", headers=hdr(org)).json()["id"] == new.json()["run"]["id"]
    assert all_rows(api, org, "skus", old["id"]) == old_skus                                    # immutable
    assert api.get("/planning/recommendations", headers=hdr(org), params={"run_id": old["id"], "limit": 500}).json()["items"] == old_recs["items"]
    changed = {r["sku"]: r for r in all_rows(api, org, "skus")[1]}[sku]
    was = {r["sku"]: r for r in old_skus[1]}[sku]
    assert changed["current_units"] == was["current_units"] + 7
    history = api.get("/analysis/runs", headers=hdr(org)).json()
    ids = [h["id"] for h in history]
    assert ids.index(new.json()["run"]["id"]) < ids.index(old["id"])                            # newest first


def test_the_date_can_be_a_past_day_but_not_a_future_one(api, org):
    assert start(api, org, as_of="2026-10-26").status_code == 422 and "future" in start(api, org, as_of="2026-10-26").json()["detail"]
    today = start(api, org, as_of=v2_last.isoformat())
    assert today.json()["run"]["now_hour"] == 11                                                # asking for today by date is asking for now
    past = start(api, org, as_of="2026-10-24")
    assert past.status_code == 201 and (past.json()["run"]["as_of"], past.json()["run"]["now_hour"], past.json()["run"]["now_minute"]) == ("2026-10-24", 23, 59)
    assert api.post("/analysis/runs", json={"as_of": "yesterday"}, headers=hdr(org)).status_code == 422
    latest = api.get("/analysis/runs/latest", headers=hdr(org)).json()
    assert latest["as_of"] == v2_last.isoformat()                                               # the newest DAY is current, not the newest request


def test_a_store_without_an_opening_balance_cannot_be_analysed(api, empty):
    response = start(api, empty)
    assert response.status_code == 422 and "opening balance" in response.json()["detail"]
    assert api.get("/analysis/runs/latest", headers=hdr(empty)).status_code == 404
    assert api.get("/inventory/status", headers=hdr(empty, "staff")).status_code == 404 and api.get("/planning/recommendations", headers=hdr(empty)).status_code == 404


# ---------------------------------------------------------------- reading

def test_the_run_list_and_detail(api, org):
    start(api, org)
    runs = api.get("/analysis/runs", headers=hdr(org), params={"limit": 2}).json()
    assert len(runs) == 2 and runs[0]["as_of"] >= runs[1]["as_of"]
    latest = api.get("/analysis/runs/latest", headers=hdr(org)).json()
    assert latest["id"] == runs[0]["id"] and latest["tables"]["skus"] == 50 and set(latest["tables"]) == set(TABLES)
    assert api.get(f"/analysis/runs/{latest['id']}", headers=hdr(org)).json() == latest
    assert {"categories_attention", "purchase_budget", "data_score"} <= set(latest["summary"]) and 0 <= latest["quality"]["score"] <= 100
    assert api.get("/analysis/runs/not-a-uuid", headers=hdr(org)).status_code == 422
    assert api.get(f"/analysis/runs/{uuid.uuid4()}", headers=hdr(org)).status_code == 404
    for params in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
        assert api.get("/analysis/runs", headers=hdr(org), params=params).status_code == 422


def test_tables_are_paged_and_unknown_tables_are_refused(api, org):
    page = api.get("/analysis/runs/latest/tables/skus", headers=hdr(org), params={"limit": 7, "offset": 10}).json()
    full = all_rows(api, org, "skus")[1]
    assert page["rows"] == full[10:17] and page["total"] == 50 and (page["limit"], page["offset"]) == (7, 10)
    assert api.get("/analysis/runs/latest/tables/nonsense", headers=hdr(org)).status_code == 404
    assert api.get("/analysis/runs/latest/tables/skus", headers=hdr(org), params={"limit": 1001}).status_code == 422


def test_inventory_status_shows_stock_and_cover_most_urgent_first_and_never_costs(api, org):
    body = api.get("/inventory/status", headers=hdr(org, "staff"), params={"limit": 500}).json()
    assert body["total"] == 50 and set(body["items"][0]) == set(routes.INVENTORY_COLUMNS)
    assert not {"unit_cost", "unit_price", "inventory_value", "target_margin", "suggested_order_cost"} & set(body["items"][0])
    critical = [i["critical"] for i in body["items"]]
    assert critical == sorted(critical, reverse=True) and any(critical)
    within = [i["days_cover"] for i in body["items"] if i["critical"]]
    assert within == sorted(within)
    under = api.get("/inventory/status", headers=hdr(org, "staff"), params={"status": "Understock"}).json()
    assert under["total"] > 0 and {i["status"] for i in under["items"]} == {"Understock"}
    one_category = body["items"][0]["category"]
    assert {i["category"] for i in api.get("/inventory/status", headers=hdr(org, "staff"), params={"category": one_category}).json()["items"]} == {one_category}
    assert api.get("/inventory/status", headers=hdr(org, "staff"), params={"critical": "false", "limit": 500}).json()["total"] == 50 - sum(critical)
    sku = body["items"][0]["sku"]
    found = api.get("/inventory/status", headers=hdr(org, "staff"), params={"q": sku[:3].lower()}).json()
    assert found["total"] >= 1 and all(sku[:3].lower() in (i["sku"] + i["item_name"]).lower() for i in found["items"])
    assert api.get("/inventory/status", headers=hdr(org, "staff"), params={"limit": 5, "offset": 5}).json()["items"] == body["items"][5:10]


def test_staff_can_see_stock_but_not_plans_and_only_managers_can_start_an_analysis(api, org):
    assert api.get("/inventory/status", headers=hdr(org, "staff")).status_code == 200
    for path in ("/analysis/runs", "/analysis/runs/latest", "/analysis/runs/latest/tables/order_lines", "/planning/recommendations"):
        assert api.get(path, headers=hdr(org, "staff")).status_code == 403, path
    assert api.post("/analysis/runs", json={}, headers=hdr(org, "staff")).status_code == 403


def test_another_organisation_sees_none_of_it(api, org, other):
    mine = api.get("/analysis/runs/latest", headers=hdr(org)).json()["id"]
    assert api.get(f"/analysis/runs/{mine}", headers=hdr(other)).status_code == 404
    assert api.get(f"/analysis/runs/{mine}/tables/skus", headers=hdr(other)).status_code == 404
    rec = api.get("/planning/recommendations", headers=hdr(org)).json()["items"][0]["id"]
    assert api.get(f"/planning/recommendations/{rec}", headers=hdr(other)).status_code == 404
    assert api.get("/planning/recommendations", headers=hdr(other, "owner"), params={"run_id": mine}).status_code == 404
    assert api.get("/analysis/runs", headers=hdr(other)).json() == []
    attacker = {**other.headers("owner"), "X-Tenant-Id": str(org.tenant), "X-Store-Id": str(org.store)}
    assert api.get("/analysis/runs", headers=attacker).status_code == 403


# ---------------------------------------------------------------- audit, logs, immutability

def test_a_run_is_audited_and_logged_under_the_request_that_made_it(api, other):
    with capture_logs() as lines:
        response = api.post("/analysis/runs", json={}, headers=hdr(other, "owner", **{"X-Request-Id": "trace-analysis-0001"}))
    assert response.status_code == 201
    events = api.get("/audit-events", headers=hdr(other, "owner"), params={"request_id": "trace-analysis-0001", "kind": "events"}).json()
    assert [e["action"] for e in events] == ["analysis.run"]
    done = next(line for line in lines if line["message"] == "analysis complete")
    assert (done["request_id"], done["tenant_id"], done["sku_count"]) == ("trace-analysis-0001", str(other.tenant), 50) and done["duration_ms"] >= 0


def test_snapshots_cannot_be_edited_or_deleted_by_anyone(database, api, org):
    start(api, org)
    for table in ("analysis_runs", "analysis_tables", "recommendations"):
        for statement in (f"UPDATE {table} SET tenant_id = tenant_id", f"DELETE FROM {table}"):
            with connect(database[provision.APP]) as c, tenant_tx(c, str(org.tenant), str(org.users["owner"])):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(statement)
            with psycopg.connect(database["admin"], autocommit=True) as admin:
                with pytest.raises(psycopg.errors.IntegrityConstraintViolation, match="append-only"):
                    admin.execute(statement)


# ---------------------------------------------------------------- large stores go through the job runner

def test_a_large_store_is_analysed_by_the_job_runner_not_inside_the_request(api, other, database, monkeypatch):
    monkeypatch.setattr(routes, "INLINE_MAX_SKUS", 10)
    queued = api.post("/analysis/runs", json={"as_of": "2026-10-24"}, headers=hdr(other))
    assert queued.status_code == 202 and queued.json()["status"] == "queued" and queued.json()["already_queued"] is False
    again = api.post("/analysis/runs", json={"as_of": "2026-10-24"}, headers=hdr(other))
    assert again.json()["job_id"] == queued.json()["job_id"] and again.json()["already_queued"] is True              # asking twice is one job
    with connect(database[provision.WORKER]) as worker:
        stats = run_batch(worker, DEFAULT_HANDLERS, services={"now_fn": NOW}, backoff_base_seconds=0, backoff_cap_seconds=0)
    assert stats.done >= 1
    job = api.get(f"/jobs/{queued.json()['job_id']}", headers=hdr(other)).json()
    assert job["status"] == "done" and job["result"]["as_of"] == "2026-10-24" and job["result"]["created"] is True and job["result"]["sku_count"] == 50
    assert api.get(f"/analysis/runs/{job['result']['run_id']}", headers=hdr(other)).json()["as_of"] == "2026-10-24"


def test_an_analysis_job_that_can_never_succeed_is_dead_lettered_at_once(database, empty):
    from app.persistence.jobs import enqueue
    with connect(database[provision.APP]) as c:
        job = enqueue(c, str(empty.tenant), "analysis.run", {}, user_id=str(empty.users["owner"]), store_id=str(empty.store)).job_id
    with connect(database[provision.WORKER]) as worker:
        run_batch(worker, DEFAULT_HANDLERS, services={"now_fn": NOW}, backoff_base_seconds=0, backoff_cap_seconds=0)
    with psycopg.connect(database["admin"], row_factory=psycopg.rows.dict_row) as admin:
        row = admin.execute("SELECT status, attempts, last_error FROM jobs WHERE id = %s", (job,)).fetchone()
    assert row["status"] == "dead" and row["attempts"] == 1 and "opening balance" in row["last_error"]
