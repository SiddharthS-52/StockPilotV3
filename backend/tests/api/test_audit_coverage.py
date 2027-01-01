"""Step 3.3: every endpoint that changes anything leaves a trail: who, in which role's name, under which request, and what it did.

The endpoints are DISCOVERED from the application. A new endpoint that writes, without either a scenario here or a stated reason why it
needs none, fails this test, so "every state change is traceable" cannot quietly stop being true.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.api.routes import router
from app.api.settings import Settings
from app.domain.permissions import Role
from app.persistence import provision, workflow_store
from app.persistence.db import connect
from app.persistence.jobs import enqueue, run_batch
from app.persistence.storage import LocalDirectoryStorage
from app.persistence.v2_migration import MigrationContext, migrate_v2
from tests.api.conftest import AUDIENCE, ISSUER
from tests.api.test_analysis_api import BareOrg
from tests.support.scenarios import worked_store

NOW = lambda: datetime(2026, 10, 25, 15, 0, tzinfo=timezone.utc)
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
NO_TRAIL_NEEDED = {("POST", "/scans/resolve"): "reads only: resolves a scanned code to products and changes nothing"}

# what the semantic (why) event of each endpoint is called
EXPECTED = {
    ("POST", "/team/invitations"): "team.invited", ("POST", "/invitations/accept"): "team.joined", ("PATCH", "/team/members/{membership_id}"): "team.role_changed",
    ("DELETE", "/team/members/{membership_id}"): "team.removed", ("POST", "/imports/sales"): "import.posted", ("POST", "/imports/receipts"): "import.posted",
    ("POST", "/analysis/runs"): "analysis.run", ("POST", "/jobs/{job_id}/retry"): "job.retried",
    ("POST", "/workflow/purchase-orders"): "workflow.create", ("POST", "/workflow/purchase-orders/from-recommendations"): "workflow.create",
    ("PATCH", "/workflow/items/{item_id}"): "workflow.edit", ("POST", "/workflow/items/{item_id}/submit"): "workflow.submit",
    ("POST", "/workflow/items/{item_id}/withdraw"): "workflow.withdraw", ("POST", "/workflow/items/{item_id}/cancel"): "workflow.cancel",
    ("POST", "/workflow/items/{item_id}/approve"): "workflow.approve", ("POST", "/workflow/items/{item_id}/reject"): "workflow.reject",
    ("POST", "/workflow/items/{item_id}/retry"): "workflow.retry", ("PUT", "/workflow/policy"): "workflow.policy",
}


def mutating_endpoints():
    return sorted((m, r.path) for r in router.routes for m in r.methods if m in MUTATING)


@pytest.fixture(scope="module")
def world(database, signer, verifier, tmp_path_factory):
    path = tmp_path_factory.mktemp("v2") / "v2.sqlite3"
    worked_store(path, seed=1)
    org = BareOrg(database, signer, "AC")
    with connect(database[provision.APP]) as c:
        migrate_v2(c, MigrationContext(str(org.tenant), str(org.store), str(org.users["owner"]), Role.OWNER), path)
    settings = Settings(database[provision.APP], ISSUER, AUDIENCE, worker_database_url=database[provision.WORKER], cron_secret="cron-secret-for-tests")
    client = TestClient(create_app(settings, verifier, storage=LocalDirectoryStorage(tmp_path_factory.mktemp("blobs")), now_fn=NOW), raise_server_exceptions=False)
    return org, client


def sql(database, query, *params):
    with psycopg.connect(database["admin"], autocommit=True, row_factory=psycopg.rows.dict_row) as c:
        cur = c.execute(query, params)
        return cur.fetchall() if cur.description else []


@pytest.fixture(scope="module")
def calls(world, database, signer):
    """Run one realistic scenario that uses every writing endpoint once, each call under its own request id. Returns what was called."""
    org, client = world
    made = []

    def call(method, template, path, role="owner", headers=None, **kw):
        rid = f"cov-{len(made):03d}-{uuid.uuid4().hex[:8]}"
        h = {**(headers if headers is not None else org.headers(role, tenant=True, store=True)), "X-Request-Id": rid}
        response = client.request(method, path, headers=h, **kw)
        made.append({"method": method, "template": template, "request_id": rid, "status": response.status_code, "body": response.json() if response.content else None})
        return response

    # --- the team
    invited = call("POST", "/team/invitations", "/team/invitations", json={"email": "coverage.hire@x.test", "role": "staff"}).json()
    hire = {"Authorization": f"Bearer {signer.token('sub-cov-hire-' + uuid.uuid4().hex[:6], email='coverage.hire@x.test', verified=True)}"}
    call("POST", "/invitations/accept", "/invitations/accept", headers=hire, json={"tenant_id": invited["tenant_id"], "token": invited["token"]})
    members = {m["email"]: m for m in client.get("/team/members", headers=org.headers("owner", tenant=True)).json()}
    member = members["coverage.hire@x.test"]["membership_id"]
    call("PATCH", "/team/members/{membership_id}", f"/team/members/{member}", json={"role": "manager"})
    call("DELETE", "/team/members/{membership_id}", f"/team/members/{member}")

    # --- files and analysis
    top = sql(database, "SELECT sku FROM ledger_entries WHERE store_id = %s AND affects_stock GROUP BY sku ORDER BY sum(quantity_delta) DESC, sku LIMIT 1", org.store)[0]["sku"]
    call("POST", "/imports/sales", "/imports/sales", headers={**org.headers("owner", tenant=True, store=True), "Content-Type": "text/csv"},
         content=f"date,sku,units_sold,unit_price\n2026-10-25,{top},1,5.00\n".encode())
    free = sql(database, "SELECT p.sku FROM products p WHERE p.store_id = %s AND NOT EXISTS (SELECT 1 FROM ledger_entries e WHERE e.store_id = p.store_id AND e.sku = p.sku "
                         "AND e.source_type = 'invoice' AND e.occurred_on = '2026-10-25') ORDER BY p.sku LIMIT 1", org.store)[0]["sku"]
    call("POST", "/imports/receipts", "/imports/receipts", headers={**org.headers("owner", tenant=True, store=True), "Content-Type": "text/csv"},
         content=f"date,sku,units_received,unit_cost\n2026-10-25,{free},3,1.50\n".encode())
    call("POST", "/analysis/runs", "/analysis/runs", json={})

    # --- the workflow
    supplier = sql(database, "SELECT si.supplier_id, array_agg(si.sku ORDER BY si.sku) AS skus, array_agg(si.case_pack ORDER BY si.sku) AS packs FROM supplier_items si "
                             "JOIN products p ON p.store_id = si.store_id AND p.sku = si.sku AND p.unit_cost IS NOT NULL WHERE si.store_id = %s GROUP BY si.supplier_id "
                             "ORDER BY count(*) DESC LIMIT 1", org.store)[0]

    def body(cases):
        return {"supplier_id": supplier["supplier_id"], "delivery_on": "2026-10-28", "lines": [{"sku": supplier["skus"][0], "units": supplier["packs"][0] * cases}]}

    def new_item(cases):
        return call("POST", "/workflow/purchase-orders", "/workflow/purchase-orders", json=body(cases)).json()["item"]["id"]

    def step(action, template, item, **kw):
        return call("POST", f"/workflow/items/{{item_id}}/{action}", f"/workflow/items/{item}/{action}", json={"note": "because"}, **kw)

    main = new_item(70)
    call("PATCH", "/workflow/items/{item_id}", f"/workflow/items/{main}", json={"expected_version": 1, "notes": "edited"})
    step("submit", "", main)
    step("withdraw", "", main)
    step("submit", "", main)
    step("approve", "", main)                                                                  # places the order
    cancelled = new_item(71)
    step("cancel", "", cancelled)
    rejected = new_item(72)
    step("submit", "", rejected)
    step("reject", "", rejected)
    failing = new_item(73)
    step("submit", "", failing)
    real = workflow_store._place_purchase_order
    workflow_store._place_purchase_order = lambda *a, **k: (_ for _ in ()).throw(workflow_store.ExecutionError("portal closed"))
    try:
        step("approve", "", failing)
    finally:
        workflow_store._place_purchase_order = real
    step("retry", "", failing)
    recs = client.get("/planning/recommendations", headers=org.headers("owner", tenant=True, store=True), params={"kind": "reorder", "limit": 5}).json()["items"]
    call("POST", "/workflow/purchase-orders/from-recommendations", "/workflow/purchase-orders/from-recommendations", json={"recommendation_ids": [r["id"] for r in recs[:2]]})
    call("PUT", "/workflow/policy", "/workflow/policy", json={"weekly_budget": None, "owner_approval_above": None})

    # --- a dead job, sent back
    with connect(database[provision.APP]) as c:
        job = enqueue(c, str(org.tenant), "coverage.dead", {}, user_id=str(org.users["owner"]), max_attempts=1).job_id
    with connect(database[provision.WORKER]) as worker:
        run_batch(worker, {"coverage.dead": lambda conn, ctx: 1 / 0}, backoff_base_seconds=0, backoff_cap_seconds=0)
    call("POST", "/jobs/{job_id}/retry", f"/jobs/{job}/retry")
    return org, client, made


def test_every_endpoint_that_writes_has_a_scenario_or_a_stated_reason():
    found = set(mutating_endpoints())
    assert found == set(EXPECTED) | set(NO_TRAIL_NEEDED), f"new writing endpoints need a scenario above: {sorted(found - set(EXPECTED) - set(NO_TRAIL_NEEDED))}"


@pytest.mark.parametrize("method,template", sorted(EXPECTED))
def test_each_write_leaves_a_trail_with_its_actor_and_request(calls, method, template):
    org, client, made = calls
    done = [c for c in made if (c["method"], c["template"]) == (method, template) and c["status"] in (200, 201, 204)]
    assert done, f"the scenario never made a successful {method} {template}; statuses: {[c['status'] for c in made if (c['method'], c['template']) == (method, template)]}"
    mine = client.get("/audit-events", headers=org.headers("owner", tenant=True), params={"request_id": done[0]["request_id"], "kind": "events", "detail": "true"}).json()
    actions = [e["action"] for e in mine]
    assert EXPECTED[(method, template)] in actions, (done[0]["request_id"], actions)
    event = next(e for e in mine if e["action"] == EXPECTED[(method, template)])
    assert event["request_id"] == done[0]["request_id"] and event["entity_type"] and event["entity_id"]
    if method != "POST" or "accept" not in template:
        assert event["actor_user_id"] == str(org.users["owner"]) or template == "/invitations/accept"


def test_the_changes_themselves_are_in_the_trail_not_only_the_reasons(calls, database):
    """The approval, the import and the edit each show WHAT changed, recorded by the database under the same request."""
    org, client, made = calls
    rows = lambda rid, **p: client.get("/audit-events", headers=org.headers("owner", tenant=True), params={"request_id": rid, "kind": "rows", "detail": "true", **p}).json()
    approve = next(c for c in made if c["template"] == "/workflow/items/{item_id}/approve" and c["status"] == 200 and c["body"]["item"]["state"] == "executed")
    assert {(r["action"], r["entity_type"]) for r in rows(approve["request_id"])} == {("row.insert", "purchase_orders"), ("row.insert", "purchase_order_lines")}
    sales = next(c for c in made if c["template"] == "/imports/sales")
    assert rows(sales["request_id"]) == [] or all(r["entity_type"] != "ledger_entries" for r in rows(sales["request_id"]))        # the ledger is its own history
    role = next(c for c in made if c["template"] == "/team/members/{membership_id}" and c["method"] == "PATCH")
    [change] = [r for r in rows(role["request_id"]) if r["entity_type"] == "memberships"]
    assert (change["before"]["role"], change["after"]["role"], change["changes"]) == ("staff", "manager", ["role"])
    removal = next(c for c in made if c["method"] == "DELETE")
    assert [r["action"] for r in rows(removal["request_id"]) if r["entity_type"] == "memberships"] == ["row.delete"]
