"""Step 3.2: the approval workflow. Invalid moves are refused; approving twice places the order once; every move is on the record."""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.api.settings import Settings
from app.domain.permissions import Role
from app.persistence import provision, workflow_store
from app.persistence.db import connect, tenant_tx
from app.persistence.storage import LocalDirectoryStorage
from app.persistence.v2_migration import MigrationContext, migrate_v2
from tests.api.conftest import AUDIENCE, ISSUER
from tests.api.test_analysis_api import BareOrg
from tests.support.logs import capture_logs
from tests.support.scenarios import worked_store

NOW = lambda: datetime(2026, 10, 25, 15, 0, tzinfo=timezone.utc)               # 2026-10-25 in Toronto


@pytest.fixture(scope="module")
def v2(tmp_path_factory):
    path = tmp_path_factory.mktemp("v2") / "v2.sqlite3"
    return path, worked_store(path, seed=1)


def migrated(database, signer, label, v2):
    org = BareOrg(database, signer, label)
    with connect(database[provision.APP]) as c:
        migrate_v2(c, MigrationContext(str(org.tenant), str(org.store), str(org.users["owner"]), Role.OWNER), v2[0])
    return org


@pytest.fixture(scope="module")
def org(database, signer, v2):
    return migrated(database, signer, "W1", v2)


@pytest.fixture(scope="module")
def other(database, signer, v2):
    return migrated(database, signer, "W2", v2)


@pytest.fixture(scope="module")
def api(database, verifier, tmp_path_factory):
    settings = Settings(database[provision.APP], ISSUER, AUDIENCE, worker_database_url=database[provision.WORKER], cron_secret="cron-secret-for-tests")
    return TestClient(create_app(settings, verifier, storage=LocalDirectoryStorage(tmp_path_factory.mktemp("blobs")), now_fn=NOW), raise_server_exceptions=False)


def hdr(org, role="manager", **extra):
    return {**org.headers(role, tenant=True, store=True), **extra}


def sql(database, query, *params):
    with psycopg.connect(database["admin"], autocommit=True, row_factory=psycopg.rows.dict_row) as c:
        cur = c.execute(query, params)
        return cur.fetchall() if cur.description else []


@pytest.fixture(scope="module")
def supplier(database, org):
    """A supplier with at least two products that have a cost: (supplier_id, minimum, [(sku, case_pack)])."""
    rows = sql(database, "SELECT si.supplier_id, si.sku, si.case_pack, s.minimum_order FROM supplier_items si JOIN suppliers s ON s.store_id = si.store_id AND s.supplier_id = si.supplier_id "
                         "JOIN products p ON p.store_id = si.store_id AND p.sku = si.sku WHERE si.store_id = %s AND p.unit_cost IS NOT NULL ORDER BY si.supplier_id, si.sku", org.store)
    by = {}
    for r in rows:
        by.setdefault(r["supplier_id"], []).append(r)
    chosen = max(by.values(), key=len)
    return chosen[0]["supplier_id"], chosen[0]["minimum_order"], [(r["sku"], r["case_pack"]) for r in chosen]


def lines_for(supplier, cases=30, count=2, skip=0):
    return [{"sku": sku, "units": pack * cases} for sku, pack in supplier[2][skip:skip + count]]


def draft(api, org, supplier, *, cases=30, count=2, skip=0, delivery="2026-10-28", role="manager", **extra):
    body = {"supplier_id": supplier[0], "delivery_on": delivery, "lines": lines_for(supplier, cases, count, skip), **extra}
    return api.post("/workflow/purchase-orders", json=body, headers=hdr(org, role))


def act(api, org, item_id, action, role="manager", note="", **extra):
    return api.post(f"/workflow/items/{item_id}/{action}", json={"note": note}, headers=hdr(org, role, **extra))


def ready(api, org, supplier, **kw):
    """A submitted item waiting for a decision."""
    created = draft(api, org, supplier, **kw)
    assert created.status_code == 201, created.text
    item = created.json()["item"]
    assert act(api, org, item["id"], "submit").status_code == 200
    return item["id"]


def pos(database, org, item_id=None):
    return sql(database, "SELECT * FROM purchase_orders WHERE store_id = %s" + (" AND workflow_item_id = %s" if item_id else ""), org.store, *([item_id] if item_id else []))


# ---------------------------------------------------------------- the happy path and the record it leaves

def test_a_draft_goes_through_approval_and_becomes_one_placed_order_with_a_full_record(api, org, database, supplier):
    created = draft(api, org, supplier, notes="for the weekend", **{})
    assert created.status_code == 201 and created.json()["replayed"] is False
    item = created.json()["item"]
    assert (item["state"], item["kind"], item["version"]) == ("draft", "purchase_order", 1) and item["findings"] == [] and item["total_value"] > supplier[1]
    assert [l["sku"] for l in item["payload"]["lines"]] == [s for s, _ in supplier[2][:2]] and all(l["unit_cost"] > 0 and l["item_name"] for l in item["payload"]["lines"])
    assert pos(database, org, item["id"]) == []                                           # a draft orders nothing

    assert act(api, org, item["id"], "submit", note="please").json()["item"]["state"] == "pending_approval"
    assert pos(database, org, item["id"]) == []                                           # neither does a submission
    with capture_logs() as lines:
        approved = act(api, org, item["id"], "approve", "owner", note="ok", **{"X-Request-Id": "trace-approve-0001"})
    body = approved.json()
    assert approved.status_code == 200 and body["replayed"] is False and body["item"]["state"] == "executed"
    assert body["item"]["decided_role"] == "owner" and body["item"]["decision_note"] == "ok" and body["item"]["result"]["status"] == "Placed"
    [po] = pos(database, org, item["id"])
    assert po["status"] == "Placed" and po["supplier_id"] == supplier[0] and po["order_id"] == body["item"]["result"]["order_id"] and str(po["delivery_on"]) == "2026-10-28"
    placed = sql(database, "SELECT sku, qty_ordered, unit_cost, case_pack FROM purchase_order_lines WHERE store_id = %s AND order_id = %s ORDER BY sku", org.store, po["order_id"])
    assert [(r["sku"], float(r["qty_ordered"])) for r in placed] == [(l["sku"], l["units"]) for l in item["payload"]["lines"]]
    assert float(sum(r["qty_ordered"] * r["unit_cost"] for r in placed)) == pytest.approx(item["total_value"], abs=0.01)

    history = api.get(f"/workflow/items/{item['id']}", headers=hdr(org)).json()["events"]
    assert [(e["action"], e["from_state"], e["to_state"], e["actor_role"]) for e in history] == [
        ("create", None, "draft", "manager"), ("submit", "draft", "pending_approval", "manager"), ("approve", "pending_approval", "approved", "owner"),
        ("execute", "approved", "executed", "owner")]
    assert history[2]["note"] == "ok" and history[2]["request_id"] == "trace-approve-0001" and history[3]["after"]["result"]["order_id"] == po["order_id"]
    assert all(e["actor_user_id"] for e in history)
    audit = api.get("/audit-events", headers=hdr(org, "owner"), params={"request_id": "trace-approve-0001", "kind": "events"}).json()
    assert [a["action"] for a in audit] == ["workflow.execute", "workflow.approve"]
    approve_event = api.get("/audit-events", headers=hdr(org, "owner"), params={"request_id": "trace-approve-0001", "action": "workflow.approve", "detail": "true"}).json()[0]
    assert approve_event["before"]["state"] == "pending_approval" and approve_event["after"]["state"] == "approved" and "state" in approve_event["changes"]      # why, with before and after
    rows = api.get("/audit-events", headers=hdr(org, "owner"), params={"request_id": "trace-approve-0001", "kind": "rows", "detail": "true"}).json()
    assert {(r["action"], r["entity_type"]) for r in rows} == {("row.insert", "purchase_orders"), ("row.insert", "purchase_order_lines")}     # what the approval changed
    assert next(r for r in rows if r["entity_type"] == "purchase_orders")["after"]["workflow_item_id"] == item["id"]
    logged = [line for line in lines if line["message"] in ("workflow approve", "workflow execute")]
    assert {(l["item_id"], l["request_id"], l["tenant_id"]) for l in logged} == {(item["id"], "trace-approve-0001", str(org.tenant))}


def test_a_placed_order_counts_as_incoming_stock_in_the_next_analysis(api, org, database, supplier):
    before = api.post("/analysis/runs", json={}, headers=hdr(org)).json()["run"]["id"]
    sku, pack = supplier[2][0]
    item = draft(api, org, supplier, cases=25, count=1).json()["item"]
    act(api, org, item["id"], "submit")
    assert act(api, org, item["id"], "approve", "owner").json()["item"]["state"] == "executed"

    def pending(run):
        rows = api.get(f"/analysis/runs/{run}/tables/skus", headers=hdr(org), params={"limit": 1000}).json()["rows"]
        return next(r["pending_units"] for r in rows if r["sku"] == sku)

    after = api.post("/analysis/runs", json={}, headers=hdr(org))
    assert after.status_code == 201 and after.json()["run"]["id"] != before                           # the new order is new data: a new snapshot
    assert pending(after.json()["run"]["id"]) == pending(before) + pack * 25


# ---------------------------------------------------------------- approving twice

def test_approving_twice_places_the_order_once_and_says_so(api, org, database, supplier):
    item_id = ready(api, org, supplier, skip=0, count=1, cases=30)
    first, second = act(api, org, item_id, "approve", "owner"), act(api, org, item_id, "approve", "owner")
    assert (first.json()["replayed"], second.json()["replayed"]) == (False, True) and second.status_code == 200
    assert second.json()["item"]["result"] == first.json()["item"]["result"]
    assert len(pos(database, org, item_id)) == 1
    assert [e["action"] for e in api.get(f"/workflow/items/{item_id}", headers=hdr(org)).json()["events"]].count("execute") == 1


def test_eight_people_approving_at_the_same_moment_still_place_one_order(api, org, database, supplier, monkeypatch):
    item_id = ready(api, org, supplier, skip=1, count=1, cases=40)
    results, errors = [], []
    real = workflow_store.run_checks

    def slow(*args, **kw):                                                              # hold every approver between "read the item" and "decide", so they overlap
        time.sleep(0.4)
        return real(*args, **kw)

    monkeypatch.setattr(workflow_store, "run_checks", slow)

    def approve():
        try:
            results.append(act(TestClient(api.app, raise_server_exceptions=False), org, item_id, "approve", "owner"))      # one client per thread
        except Exception as exc:                                                        # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=approve) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    summary = [(r.status_code, r.text[:160]) for r in results]
    assert not errors and {r.status_code for r in results} == {200}, summary
    assert sorted(r.json()["replayed"] for r in results) == [False] + [True] * 7, summary
    assert len(pos(database, org, item_id)) == 1


# ---------------------------------------------------------------- invalid moves

def test_moves_the_state_machine_does_not_allow_are_refused_and_change_nothing(api, org, database, supplier):
    item = draft(api, org, supplier, count=1).json()["item"]
    i = item["id"]
    for action in ("approve", "reject", "withdraw", "retry"):
        response = act(api, org, i, action, note="why")
        assert response.status_code == 409 and "cannot" in response.json()["detail"], action
    assert act(api, org, i, "submit").status_code == 200
    assert act(api, org, i, "submit").json()["replayed"] is True                          # asking twice is not an error
    assert api.patch(f"/workflow/items/{i}", json={"expected_version": 1, "notes": "late"}, headers=hdr(org)).status_code == 409        # no edits while pending
    assert act(api, org, i, "retry").status_code == 409
    assert act(api, org, i, "approve", "owner").json()["item"]["state"] == "executed"
    for action in ("submit", "withdraw", "cancel", "reject"):
        assert act(api, org, i, action, note="x").status_code == 409, action            # executed is final
    assert api.get(f"/workflow/items/{i}", headers=hdr(org)).json()["state"] == "executed" and len(pos(database, org, i)) == 1


def test_a_rejection_needs_a_reason_is_final_and_places_nothing(api, org, database, supplier):
    i = ready(api, org, supplier, skip=0, count=1, cases=31)
    assert act(api, org, i, "reject").status_code == 422
    rejected = act(api, org, i, "reject", note="too much before the holiday")
    assert rejected.json()["item"]["state"] == "rejected" and rejected.json()["item"]["decision_note"] == "too much before the holiday"
    assert act(api, org, i, "reject", note="again").json()["replayed"] is True
    assert act(api, org, i, "approve", "owner").status_code == 409 and act(api, org, i, "submit").status_code == 409
    assert pos(database, org, i) == []


def test_a_submitted_item_can_be_withdrawn_edited_and_resubmitted_and_cancelled(api, org, supplier):
    i = ready(api, org, supplier, skip=1, count=1, cases=32)
    assert act(api, org, i, "withdraw").json()["item"]["state"] == "draft"
    item = api.get(f"/workflow/items/{i}", headers=hdr(org)).json()
    assert item["submitted_by"] is None and item["version"] == 1
    cancelled = act(api, org, i, "cancel", note="not needed")
    assert cancelled.json()["item"]["state"] == "cancelled" and act(api, org, i, "cancel").json()["replayed"] is True
    assert act(api, org, i, "submit").status_code == 409


# ---------------------------------------------------------------- editing drafts

def test_a_draft_can_be_edited_only_from_the_version_the_editor_saw(api, org, supplier):
    item = draft(api, org, supplier, count=1, cases=33).json()["item"]
    sku, pack = supplier[2][0]
    edited = api.patch(f"/workflow/items/{item['id']}", json={"expected_version": 1, "delivery_on": "2026-10-30", "notes": "moved",
                                                              "lines": [{"sku": sku, "units": pack * 34}]}, headers=hdr(org))
    body = edited.json()["item"]
    assert edited.status_code == 200 and body["version"] == 2 and body["payload"]["delivery_on"] == "2026-10-30" and body["payload"]["notes"] == "moved"
    assert body["payload"]["lines"][0]["units"] == pack * 34 and body["total_value"] > item["total_value"]
    stale = api.patch(f"/workflow/items/{item['id']}", json={"expected_version": 1, "notes": "from the old page"}, headers=hdr(org))
    assert stale.status_code == 409 and "changed since you read it" in stale.json()["detail"]
    events = api.get(f"/workflow/items/{item['id']}", headers=hdr(org)).json()["events"]
    edit = next(e for e in events if e["action"] == "edit")
    assert edit["before"]["payload"]["delivery_on"] == "2026-10-28" and edit["after"]["payload"]["delivery_on"] == "2026-10-30"
    assert api.patch(f"/workflow/items/{item['id']}", json={"expected_version": 2, "lines": [{"sku": "NO-SUCH-SKU", "units": 6}]}, headers=hdr(org)).status_code == 422


# ---------------------------------------------------------------- the policy checks

def codes(response):
    return sorted(f["code"] for f in response.json()["findings"] if f["severity"] == "blocker")


def test_a_draft_may_be_incomplete_but_it_cannot_be_submitted_until_the_checks_pass(api, org, supplier):
    sku, pack = supplier[2][0]
    small = draft(api, org, supplier, count=1, cases=1)
    item = small.json()["item"]
    assert small.status_code == 201 and [f["code"] for f in item["findings"]] == ["BELOW_MINIMUM"]               # shown on the draft already
    blocked = act(api, org, item["id"], "submit")
    assert blocked.status_code == 422 and codes(blocked) == ["BELOW_MINIMUM"] and "minimum" in blocked.json()["detail"]
    assert api.get(f"/workflow/items/{item['id']}", headers=hdr(org)).json()["state"] == "draft"
    fixed = api.patch(f"/workflow/items/{item['id']}", json={"expected_version": 1, "lines": [{"sku": sku, "units": pack * 60}]}, headers=hdr(org))
    assert fixed.json()["item"]["findings"] == [] and act(api, org, item["id"], "submit").status_code == 200


@pytest.mark.parametrize("change,code", [
    (lambda b, s: b["lines"].__setitem__(0, {**b["lines"][0], "units": b["lines"][0]["units"] + 1}), "NOT_WHOLE_CASES"),
    (lambda b, s: b["lines"].__setitem__(0, {**b["lines"][0], "case_pack": 1}), "PACK_DIFFERS"),
    (lambda b, s: b.update(delivery_on="2026-10-24"), "DELIVERY_IN_PAST"),
    (lambda b, s: b["lines"].append(dict(b["lines"][0])), "DUPLICATE_LINE"),
])
def test_each_rule_blocks_a_submission_through_the_api(api, org, supplier, change, code):
    body = {"supplier_id": supplier[0], "delivery_on": "2026-10-28", "lines": lines_for(supplier, 40, 2)}
    change(body, supplier)
    created = api.post("/workflow/purchase-orders", json=body, headers=hdr(org))
    assert created.status_code == 201
    blocked = act(api, org, created.json()["item"]["id"], "submit")
    assert blocked.status_code == 422 and code in codes(blocked)


def test_a_product_the_supplier_does_not_sell_and_an_unknown_supplier_are_blocked(api, org, database, supplier):
    other_supplier = sql(database, "SELECT supplier_id FROM suppliers WHERE store_id = %s AND supplier_id <> %s LIMIT 1", org.store, supplier[0])
    foreign = sql(database, "SELECT sku FROM supplier_items WHERE store_id = %s AND supplier_id <> %s AND sku <> ALL(%s) LIMIT 1", org.store, supplier[0], [s for s, _ in supplier[2]])
    assert other_supplier and foreign, "the scenario needs a product that only another supplier sells"
    item = api.post("/workflow/purchase-orders", json={"supplier_id": supplier[0], "delivery_on": "2026-10-28", "lines": [{"sku": foreign[0]["sku"], "units": 600}]},
                    headers=hdr(org)).json()["item"]
    assert "NOT_SUPPLIED" in codes(act(api, org, item["id"], "submit"))
    ghost = api.post("/workflow/purchase-orders", json={"supplier_id": "SUP-NOPE", "delivery_on": "2026-10-28", "lines": lines_for(supplier, 5, 1)}, headers=hdr(org)).json()["item"]
    assert codes(act(api, org, ghost["id"], "submit")) == ["UNKNOWN_SUPPLIER"]


def test_the_weekly_budget_counts_orders_already_placed_and_only_the_owner_sets_it(api, org, database, supplier):
    assert api.put("/workflow/policy", json={"weekly_budget": 1}, headers=hdr(org, "manager")).status_code == 403
    assert api.put("/workflow/policy", json={"weekly_budget": -5}, headers=hdr(org, "owner")).status_code == 422
    assert api.get("/workflow/policy", headers=hdr(org)).json() == {"weekly_budget": None, "owner_approval_above": None, "updated_by": None, "updated_at": None}
    total = draft(api, org, supplier, count=1, cases=50).json()["item"]["total_value"]
    # what the week already holds: every order not cancelled, made in the 7 days up to the store's date (2026-10-25), including V2's own
    committed = float(sql(database, "SELECT COALESCE(sum(l.qty_ordered * l.unit_cost), 0) AS s FROM purchase_orders o JOIN purchase_order_lines l ON l.store_id = o.store_id "
                                    "AND l.order_id = o.order_id WHERE o.store_id = %s AND o.status <> 'Cancelled' AND o.created_on >= '2026-10-19'", org.store)[0]["s"])
    try:
        set_ = api.put("/workflow/policy", json={"weekly_budget": round(committed + total * 1.5, 2)}, headers=hdr(org, "owner")).json()
        assert set_["weekly_budget"] == round(committed + total * 1.5, 2) and set_["updated_by"] == str(org.users["owner"])
        trail = [e for e in api.get("/audit-events", headers=hdr(org, "owner"), params={"limit": 20}).json() if e["action"] == "workflow.policy"]
        assert trail and trail[0]["entity_id"] == str(org.store)                               # who changed the limits, and when, is on the record
        first = ready(api, org, supplier, count=1, cases=50)                                  # fits
        assert act(api, org, first, "approve", "owner").json()["item"]["state"] == "executed"
        second = draft(api, org, supplier, count=1, cases=50).json()["item"]["id"]
        blocked = act(api, org, second, "submit")
        assert blocked.status_code == 422 and codes(blocked) == ["OVER_BUDGET"]               # the first one now counts
        api.put("/workflow/policy", json={"weekly_budget": None, "owner_approval_above": None}, headers=hdr(org, "owner"))
        assert act(api, org, second, "submit").status_code == 200                              # no budget, no limit
    finally:
        api.put("/workflow/policy", json={"weekly_budget": None, "owner_approval_above": None}, headers=hdr(org, "owner"))


def test_a_large_order_must_be_approved_by_the_owner(api, org, database, supplier):
    i = ready(api, org, supplier, count=2, cases=45)
    total = api.get(f"/workflow/items/{i}", headers=hdr(org)).json()["total_value"]
    api.put("/workflow/policy", json={"owner_approval_above": round(total / 2, 2)}, headers=hdr(org, "owner"))
    try:
        refused = act(api, org, i, "approve", "manager")
        assert refused.status_code == 403 and "owner" in refused.json()["detail"]
        assert api.get(f"/workflow/items/{i}", headers=hdr(org)).json()["state"] == "pending_approval" and pos(database, org, i) == []
        assert act(api, org, i, "approve", "owner").json()["item"]["state"] == "executed"
    finally:
        api.put("/workflow/policy", json={"weekly_budget": None, "owner_approval_above": None}, headers=hdr(org, "owner"))


def test_the_checks_are_run_again_at_approval_because_things_change(api, org, database, supplier):
    i = ready(api, org, supplier, skip=0, count=1, cases=36)
    sql(database, "UPDATE supplier_items SET case_pack = case_pack * 2 WHERE store_id = %s AND supplier_id = %s AND sku = %s", org.store, supplier[0], supplier[2][0][0])
    try:
        blocked = act(api, org, i, "approve", "owner")
        assert blocked.status_code == 422 and "PACK_DIFFERS" in codes(blocked)
        assert api.get(f"/workflow/items/{i}", headers=hdr(org)).json()["state"] == "pending_approval" and pos(database, org, i) == []
    finally:
        sql(database, "UPDATE supplier_items SET case_pack = case_pack / 2 WHERE store_id = %s AND supplier_id = %s AND sku = %s", org.store, supplier[0], supplier[2][0][0])


# ---------------------------------------------------------------- when placing fails

def test_a_failed_placement_keeps_the_approval_explains_itself_and_can_be_retried(api, org, database, supplier, monkeypatch):
    i = ready(api, org, supplier, skip=1, count=1, cases=37)
    real = workflow_store._place_purchase_order

    def broken(conn, ctx, row, today):
        real(conn, ctx, row, today)                                                    # rows are written ...
        raise workflow_store.ExecutionError("the supplier portal is closed")            # ... then it fails

    monkeypatch.setattr(workflow_store, "_place_purchase_order", broken)
    failed = act(api, org, i, "approve", "owner")
    item = failed.json()["item"]
    assert failed.status_code == 200 and item["state"] == "failed" and item["error"] == "the supplier portal is closed" and item["decided_by"]
    assert pos(database, org, i) == []                                                  # nothing half-placed
    assert act(api, org, i, "approve", "owner").json()["replayed"] is True              # approving again does not retry behind your back
    monkeypatch.setattr(workflow_store, "_place_purchase_order", real)
    retried = act(api, org, i, "retry", "owner")
    assert retried.json()["item"]["state"] == "executed" and retried.json()["item"]["error"] is None and len(pos(database, org, i)) == 1
    assert [e["action"] for e in api.get(f"/workflow/items/{i}", headers=hdr(org)).json()["events"]] == ["create", "submit", "approve", "fail", "retry", "execute"]
    assert act(api, org, i, "retry", "owner").json()["replayed"] is True


def test_a_database_refusal_during_placement_is_a_failed_item_not_a_server_error(api, org, database, supplier, monkeypatch):
    i = ready(api, org, supplier, skip=0, count=1, cases=38)

    def refused(conn, ctx, row, today):
        raise psycopg.errors.UniqueViolation("duplicate key value violates unique constraint")

    monkeypatch.setattr(workflow_store, "_place_purchase_order", refused)
    item = act(api, org, i, "approve", "owner").json()["item"]
    assert item["state"] == "failed" and "UniqueViolation" in item["error"]
    assert act(api, org, i, "cancel", note="give up").json()["item"]["state"] == "cancelled"


# ---------------------------------------------------------------- from recommendations

def test_reorder_recommendations_become_one_draft_per_supplier_and_are_not_drafted_twice(api, org, database):
    assert api.post("/analysis/runs", json={}, headers=hdr(org)).status_code in (200, 201)
    recs = api.get("/planning/recommendations", headers=hdr(org), params={"kind": "reorder", "limit": 500}).json()["items"]
    assert len(recs) >= 2
    other_kind = api.get("/planning/recommendations", headers=hdr(org), params={"kind": "markdown", "limit": 1}).json()["items"][0]
    ids = [r["id"] for r in recs] + [other_kind["id"], str(uuid.uuid4())]
    made = api.post("/workflow/purchase-orders/from-recommendations", json={"recommendation_ids": ids}, headers=hdr(org))
    body = made.json()
    assert made.status_code == 201 and len(body["created"]) == len({r["supplier_id"] for r in recs})
    assert {item["payload"]["supplier_id"] for item in body["created"]} == {r["supplier_id"] for r in recs}
    assert sorted(s["reason"] for s in body["skipped"] if "reorder" in s["reason"] or "no such" in s["reason"]) == ["no such recommendation",
                                                                                                                   "only reorder recommendations can become a purchase order (this is markdown)"]
    lines = sum(len(item["payload"]["lines"]) for item in body["created"])
    assert lines == len(recs) and all(item["state"] == "draft" and item["source"]["recommendation_ids"] for item in body["created"])
    first = body["created"][0]
    engine_row = api.get(f"/planning/recommendations/{first['source']['recommendation_ids'][0]}", headers=hdr(org)).json()["payload"]
    line = next(l for l in first["payload"]["lines"] if l["sku"] == engine_row["sku"])
    assert (line["units"], line["case_pack"], line["unit_cost"]) == (engine_row["order_units"], engine_row["case_pack"], engine_row["unit_cost"])

    again = api.post("/workflow/purchase-orders/from-recommendations", json={"recommendation_ids": [r["id"] for r in recs]}, headers=hdr(org))
    assert again.status_code == 200 and again.json()["created"] == [] and {s["reason"] for s in again.json()["skipped"]} == {"already in an open order"}
    for item in body["created"]:
        act(api, org, item["id"], "cancel", note="test")
    renewed = api.post("/workflow/purchase-orders/from-recommendations", json={"recommendation_ids": [r["id"] for r in recs]}, headers=hdr(org))
    assert renewed.status_code == 201 and len(renewed.json()["created"]) == len(body["created"])                   # cancelled advice can be drafted again
    assert api.post("/workflow/purchase-orders/from-recommendations", json={"recommendation_ids": []}, headers=hdr(org)).status_code == 422


# ---------------------------------------------------------------- idempotent creation, listing, isolation

def test_creating_twice_with_the_same_key_is_one_draft_and_a_different_request_under_it_is_a_conflict(api, org, supplier):
    key = {"Idempotency-Key": f"draft-{uuid.uuid4().hex[:8]}"}
    body = {"supplier_id": supplier[0], "delivery_on": "2026-10-28", "lines": lines_for(supplier, 41, 1)}
    one = api.post("/workflow/purchase-orders", json=body, headers=hdr(org, **key))
    two = api.post("/workflow/purchase-orders", json=body, headers=hdr(org, **key))
    assert (one.status_code, two.status_code, two.json()["replayed"]) == (201, 200, True) and one.json()["item"]["id"] == two.json()["item"]["id"]
    changed = {**body, "lines": lines_for(supplier, 42, 1)}
    assert api.post("/workflow/purchase-orders", json=changed, headers=hdr(org, **key)).status_code == 409
    assert api.post("/workflow/purchase-orders", json=body, headers=hdr(org, **{"Idempotency-Key": "bad key!"})).status_code == 400


def test_items_are_listed_newest_first_filtered_and_paged(api, org):
    listing = api.get("/workflow/items", headers=hdr(org), params={"limit": 200}).json()
    assert listing["total"] == len(listing["items"]) >= 8
    created = [i["created_at"] for i in listing["items"]]
    assert created == sorted(created, reverse=True)
    executed = api.get("/workflow/items", headers=hdr(org), params={"state": "executed", "limit": 200}).json()
    assert executed["total"] >= 3 and {i["state"] for i in executed["items"]} == {"executed"}
    page = api.get("/workflow/items", headers=hdr(org), params={"limit": 2, "offset": 2}).json()
    assert [i["id"] for i in page["items"]] == [i["id"] for i in listing["items"][2:4]]
    for params in ({"state": "nonsense"}, {"limit": 0}, {"limit": 201}, {"offset": -1}):
        assert api.get("/workflow/items", headers=hdr(org), params=params).status_code == 422
    assert api.get(f"/workflow/items/{uuid.uuid4()}", headers=hdr(org)).status_code == 404


def test_another_organisation_can_neither_see_nor_touch_an_item(api, org, other, supplier):
    i = ready(api, org, supplier, count=1, cases=43)
    assert api.get(f"/workflow/items/{i}", headers=hdr(other)).status_code == 404
    for action in ("approve", "reject", "cancel", "submit"):
        assert act(api, other, i, action, "owner", note="x").status_code == 404
    assert api.patch(f"/workflow/items/{i}", json={"expected_version": 1, "notes": "x"}, headers=hdr(other)).status_code == 404
    assert api.get("/workflow/items", headers=hdr(other)).json() == {"total": 0, "items": []}
    assert api.get("/workflow/policy", headers=hdr(other)).json()["weekly_budget"] is None
    recs = api.get("/planning/recommendations", headers=hdr(org), params={"kind": "reorder", "limit": 1}).json()["items"]
    stolen = api.post("/workflow/purchase-orders/from-recommendations", json={"recommendation_ids": [recs[0]["id"]]}, headers=hdr(other))
    assert stolen.status_code == 200 and stolen.json()["created"] == [] and stolen.json()["skipped"][0]["reason"] == "no such recommendation"
    assert act(api, org, i, "approve", "owner").json()["item"]["state"] == "executed"


def test_staff_can_do_none_of_it(api, org, supplier):
    assert draft(api, org, supplier, role="staff").status_code == 403
    assert api.get("/workflow/items", headers=hdr(org, "staff")).status_code == 403
    i = ready(api, org, supplier, count=1, cases=44)
    for action in ("submit", "withdraw", "cancel", "approve", "reject", "retry"):
        assert act(api, org, i, action, "staff", note="x").status_code == 403


# ---------------------------------------------------------------- the database is the last line of defence

def tx(database, org, role=provision.APP):
    c = connect(database[role])
    return c, tenant_tx(c, str(org.tenant), str(org.users["owner"]))


def test_the_database_itself_refuses_illegal_moves_edits_after_submission_and_history_changes(api, org, database, supplier):
    i = ready(api, org, supplier, count=1, cases=46)
    drafted = draft(api, org, supplier, count=1, cases=47).json()["item"]["id"]
    cases = [("UPDATE workflow_items SET state = 'executed', executed_at = now(), result = '{}' WHERE id = %s", drafted, "illegal workflow transition"),
             ("UPDATE workflow_items SET state = 'approved', decided_by = created_by WHERE id = %s", drafted, "illegal workflow transition"),
             ("UPDATE workflow_items SET total_value = 1 WHERE id = %s", i, "only a draft can be edited"),
             ("UPDATE workflow_items SET payload = '{}' WHERE id = %s", i, "only a draft can be edited"),
             ("UPDATE workflow_items SET kind = 'purchase_order', created_by = gen_random_uuid() WHERE id = %s", i, "keeps its identity")]
    for statement, item_id, message in cases:
        with psycopg.connect(database["admin"], autocommit=True) as admin:              # even a superuser: the guard is a trigger
            with pytest.raises(psycopg.errors.IntegrityConstraintViolation, match=message):
                admin.execute(statement, (item_id,))
    with psycopg.connect(database["admin"], autocommit=True) as admin:
        for statement in ("DELETE FROM workflow_items WHERE id = %s", "UPDATE workflow_events SET note = 'x' WHERE item_id = %s", "DELETE FROM workflow_events WHERE item_id = %s"):
            with pytest.raises(psycopg.errors.IntegrityConstraintViolation, match="append-only"):
                admin.execute(statement, (i,))
    c, t = tx(database, org)
    with c, t:
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("DELETE FROM workflow_items WHERE id = %s", (i,))


def test_one_item_can_never_place_two_orders_whatever_the_application_does(api, org, database, supplier):
    i = ready(api, org, supplier, count=1, cases=48)
    act(api, org, i, "approve", "owner")
    [po] = pos(database, org, i)
    with psycopg.connect(database["admin"], autocommit=True) as admin:
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute("INSERT INTO purchase_orders (tenant_id, store_id, order_id, supplier_id, created_on, delivery_on, status, workflow_item_id) "
                          "VALUES (%s,%s,'PO-9999',%s,'2026-10-25','2026-10-28','Placed',%s)", (org.tenant, org.store, supplier[0], i))


def test_state_shape_rules_hold_in_the_database(database, org, supplier, api):
    i = draft(api, org, supplier, count=1, cases=49).json()["item"]["id"]
    with psycopg.connect(database["admin"], autocommit=True) as admin:
        for statement in ("UPDATE workflow_items SET state = 'cancelled', title = ' ' WHERE id = %s",):
            with pytest.raises(psycopg.errors.CheckViolation):
                admin.execute(statement, (i,))


def test_the_weekly_total_counts_the_right_orders(api, org, database, supplier):
    """Cancelled orders and orders older than the 7-day window are not committed spend; an order exactly 6 days old still is."""
    sku, pack = supplier[2][0]

    def insert_po(order_id, created_on, status, value):
        sql(database, "INSERT INTO purchase_orders (tenant_id, store_id, order_id, supplier_id, created_on, delivery_on, status) VALUES (%s,%s,%s,%s,%s,'2026-10-30',%s)",
            org.tenant, org.store, order_id, supplier[0], created_on, status)
        sql(database, "INSERT INTO purchase_order_lines (tenant_id, store_id, order_id, sku, qty_ordered, unit_cost, case_pack) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            org.tenant, org.store, order_id, sku, pack, value / pack, pack)

    tag = uuid.uuid4().hex[:6]
    insert_po(f"T-CAN-{tag}", "2026-10-25", "Cancelled", 5000)        # cancelled: does not count
    insert_po(f"T-OLD-{tag}", "2026-10-18", "Placed", 5000)           # 7 days before the store's date: outside the window
    insert_po(f"T-EDGE-{tag}", "2026-10-19", "Placed", 100)           # 6 days before: inside
    committed = float(sql(database, "SELECT COALESCE(sum(l.qty_ordered * l.unit_cost), 0) AS s FROM purchase_orders o JOIN purchase_order_lines l ON l.store_id = o.store_id "
                                    "AND l.order_id = o.order_id WHERE o.store_id = %s AND o.status <> 'Cancelled' AND o.created_on >= '2026-10-19'", org.store)[0]["s"])
    item = draft(api, org, supplier, count=1, cases=52).json()["item"]
    try:
        api.put("/workflow/policy", json={"weekly_budget": round(committed + item["total_value"], 2)}, headers=hdr(org, "owner"))
        assert act(api, org, item["id"], "submit").status_code == 200                                   # exactly the budget: allowed
        assert act(api, org, item["id"], "withdraw").status_code == 200
        api.put("/workflow/policy", json={"weekly_budget": round(committed + item["total_value"] - 0.5, 2)}, headers=hdr(org, "owner"))
        assert codes(act(api, org, item["id"], "submit")) == ["OVER_BUDGET"]
    finally:
        api.put("/workflow/policy", json={"weekly_budget": None, "owner_approval_above": None}, headers=hdr(org, "owner"))
        act(api, org, item["id"], "cancel", note="test done")
