"""Step 2.5 through the API: upload a daily file, see it in the ledger, fetch the original."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.api.main import create_app
from app.api.settings import Settings
from app.persistence import provision
from tests.api.conftest import AUDIENCE, ISSUER, Org


@pytest.fixture(scope="module")
def org(database, signer):
    return Org(database, signer, "I")                      # MILK: opening 10 + receipt 6 = 16 on hand


@pytest.fixture(scope="module")
def other(database, signer):
    return Org(database, signer, "J")


def headers(org, role="manager", **extra):
    return {**org.headers(role, tenant=True, store=True), **extra}


def sales(day, sku, units, price="5.00"):
    return f"date,sku,units_sold,unit_price\n{day},{sku},{units},{price}\n".encode()


def post(client, org, path, data, role="manager", params=None, **extra):
    return client.post(path, content=data, params=params, headers=headers(org, role, **{"Content-Type": "text/csv", **extra}))


def on_hand(client, org, sku="MILK"):
    rows = client.get("/inventory/balances", headers=headers(org, "owner")).json()
    return next(r["on_hand"] for r in rows if r["sku"] == sku)


def test_an_uploaded_file_posts_and_the_stock_follows(client, org):
    response = post(client, org, "/imports/sales", sales("2026-10-24", "MILK", 4), params={"filename": "pos 24.csv"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "posted" and body["replayed"] is False and body["summary"]["created"] == 1
    assert on_hand(client, org) == "12"
    original = client.get(f"/imports/{body['batch_id']}/file", headers=headers(org))
    assert original.status_code == 200 and original.content == sales("2026-10-24", "MILK", 4)
    assert original.headers["content-type"].startswith("text/csv") and original.headers["content-disposition"] == 'attachment; filename="pos_24.csv"'
    assert original.headers["x-content-type-options"] == "nosniff"


def test_the_same_file_again_changes_nothing(client, org):
    again = post(client, org, "/imports/sales", sales("2026-10-24", "MILK", 4))
    assert again.status_code == 200 and again.json()["summary"]["created"] == 0 and again.json()["summary"]["unchanged"] == 1
    assert on_hand(client, org) == "12"


def test_a_correction_replaces_the_day(client, org):
    out = post(client, org, "/imports/sales", sales("2026-10-24", "MILK", 6)).json()
    assert (out["summary"]["reversed"], out["summary"]["created"]) == (1, 1) and on_hand(client, org) == "10"
    assert post(client, org, "/imports/sales", sales("2026-10-24", "MILK", 4)).status_code == 200      # and back


def test_an_idempotency_key_replays_and_a_different_file_under_it_conflicts(client, org):
    data = sales("2026-10-25", "MILK", 1)
    first = post(client, org, "/imports/sales", data, **{"Idempotency-Key": "u-1"})
    again = post(client, org, "/imports/sales", data, **{"Idempotency-Key": "u-1"})
    assert again.status_code == 200 and again.json()["replayed"] is True and again.json()["batch_id"] == first.json()["batch_id"]
    assert post(client, org, "/imports/sales", sales("2026-10-25", "MILK", 2), **{"Idempotency-Key": "u-1"}).status_code == 409
    assert on_hand(client, org) == "11"
    for bad in ("has space", "x" * 129, "semi;colon"):
        assert post(client, org, "/imports/sales", data, **{"Idempotency-Key": bad}).status_code == 400


def test_a_rejected_file_is_422_with_the_reasons_writes_nothing_and_is_still_downloadable(client, org):
    before = on_hand(client, org)
    response = post(client, org, "/imports/sales", sales("2026-10-26", "MILK", 999))
    body = response.json()
    assert response.status_code == 422 and body["status"] == "failed" and body["summary"]["errors"]
    assert on_hand(client, org) == before
    assert client.get(f"/imports/{body['batch_id']}/file", headers=headers(org)).content == sales("2026-10-26", "MILK", 999)
    for data in (b"", b"not,a,sales,file\n1,2,3,4\n", b"\xff\xfe\x00"):
        assert post(client, org, "/imports/sales", data).status_code == 422


def test_receipts_are_imported_too(client, org):
    before = float(on_hand(client, org))
    data = b"date,sku,units_received,unit_cost\n2026-10-26,MILK,10,4.30\n"
    out = post(client, org, "/imports/receipts", data)
    assert out.status_code == 200 and out.json()["summary"]["created"] == 1 and out.json()["summary"]["cost_events"] == 1
    assert float(on_hand(client, org)) == before + 10
    assert post(client, org, "/imports/receipts", data).json()["summary"]["created"] == 0


def test_unknown_options_are_refused(client, org):
    assert post(client, org, "/imports/sales", sales("2026-10-26", "MILK", 1), params={"mode": "everything"}).status_code == 422
    assert post(client, org, "/imports/sales", sales("2026-10-26", "MILK", 1), params={"mode": "full_store_declared"}).status_code == 200


def test_staff_cannot_upload_and_a_manager_cannot_backdate_past_thirty_days(client, org):
    assert post(client, org, "/imports/sales", sales("2026-10-26", "MILK", 1), role="staff").status_code == 403
    assert client.get("/imports", headers=headers(org, "staff")).status_code == 403
    count = len(client.get("/imports", headers=headers(org)).json())
    refused = post(client, org, "/imports/sales", sales("2026-09-01", "MILK", 1))
    assert refused.status_code == 403 and "30 day" in refused.json()["detail"]
    assert len(client.get("/imports", headers=headers(org)).json()) == count                 # not even recorded
    assert post(client, org, "/imports/sales", sales("2026-09-01", "MILK", 1), role="owner").status_code == 422     # the owner may; this file is refused for being before the opening balance


def test_the_import_history_lists_newest_first_with_a_summary(client, org):
    rows = client.get("/imports", headers=headers(org)).json()
    assert len(rows) >= 5 and rows[0]["created_at"] >= rows[-1]["created_at"]
    assert {r["status"] for r in rows} >= {"posted", "failed"}
    first = next(r for r in rows if r["status"] == "posted" and r.get("filename") == "pos_24.csv")
    assert first["source_type"] == "pos_daily" and first["created"] == 1 and "summary" not in first
    assert len(client.get("/imports", headers=headers(org), params={"limit": 2}).json()) == 2
    for params in ({"limit": 0}, {"limit": 1000}, {"offset": -1}):
        assert client.get("/imports", headers=headers(org), params=params).status_code == 422


def test_the_size_limit_applies_whether_or_not_the_length_is_declared(client, org, monkeypatch):
    monkeypatch.setattr(routes, "MAX_BYTES", 100)
    big = b"date,sku,units_sold\n" + b"2026-10-26,MILK,1\n" * 10
    assert post(client, org, "/imports/sales", big).status_code == 413
    def chunks():
        yield big[:90]
        yield big[90:]
    assert client.post("/imports/sales", content=chunks(), headers=headers(org, **{"Content-Type": "text/csv"})).status_code == 413
    assert post(client, org, "/imports/sales", sales("2026-10-26", "MILK", 1)).status_code == 200          # small files still pass


def test_another_organisation_cannot_read_or_list_these_imports(client, org, other):
    batch = client.get("/imports", headers=headers(org)).json()[0]["batch_id"]
    assert client.get(f"/imports/{batch}/file", headers=headers(other, "owner")).status_code == 404
    assert client.get("/imports", headers=headers(other, "owner")).json() == []
    attacker = {**other.headers("owner"), "X-Tenant-Id": str(org.tenant), "X-Store-Id": str(org.store)}
    assert client.get(f"/imports/{batch}/file", headers=attacker).status_code == 403
    assert client.get("/imports/not-a-uuid/file", headers=headers(org)).status_code == 422


def test_without_configured_storage_uploads_are_unavailable_not_lost(database, verifier, org):
    bare = TestClient(create_app(Settings(database[provision.APP], ISSUER, AUDIENCE), verifier), raise_server_exceptions=False)
    assert bare.post("/imports/sales", content=sales("2026-10-26", "MILK", 1), headers=headers(org)).status_code == 503
    assert bare.get("/imports/7a1d1a54-8f4f-4c1b-9a7e-0d6f0b8f2a11/file", headers=headers(org)).status_code == 503


def test_a_download_is_recorded_in_the_audit_trail(client, org):
    batch = client.get("/imports", headers=headers(org)).json()[0]["batch_id"]
    assert client.get(f"/imports/{batch}/file", headers=headers(org)).status_code == 200
    events = client.get("/audit-events", headers=headers(org), params={"limit": 20}).json()
    assert any(e["action"] == "import.file_downloaded" and e["entity_id"] == batch for e in events)
    assert any(e["action"] == "import.posted" for e in events)


def test_a_batch_of_one_store_cannot_be_fetched_through_another_store_of_the_same_organisation(client, org, database):
    from app.persistence.db import connect
    import psycopg
    batch = client.get("/imports", headers=headers(org)).json()[0]["batch_id"]
    with psycopg.connect(database["admin"], autocommit=True) as c:
        second = c.execute("INSERT INTO stores (tenant_id, name, timezone, currency) VALUES (%s,'Second','America/Toronto','CAD') RETURNING id", (org.tenant,)).fetchone()[0]
        member = c.execute("SELECT id FROM memberships WHERE tenant_id = %s AND user_id = %s", (org.tenant, org.users["manager"])).fetchone()[0]
        c.execute("INSERT INTO membership_stores VALUES (%s,%s,%s)", (org.tenant, member, second))
    other_store = {**org.headers("manager", tenant=True), "X-Store-Id": str(second)}
    assert client.get(f"/imports/{batch}/file", headers=other_store).status_code == 404
    assert client.get("/imports", headers=other_store).json() == []
    assert client.get(f"/imports/{batch}/file", headers=headers(org)).status_code == 200


def test_a_declared_oversize_body_is_refused_without_being_read():
    import asyncio
    from types import SimpleNamespace
    from fastapi import HTTPException

    class Request:
        headers = {"Content-Length": str(routes.MAX_BYTES + 1)}

        def stream(self):
            raise AssertionError("the body must not be read")

    with pytest.raises(HTTPException) as refused:
        asyncio.run(routes.read_upload(Request()))
    assert refused.value.status_code == 413
