"""What the endpoints return, and that one organisation never sees another's data through them."""
from __future__ import annotations

from app.persistence import provision
from app.persistence.db import connect, tenant_tx


def get(client, org, role, path, **kw):
    return client.get(path, headers=org.headers(role, tenant=True, store=True), **kw)


def test_balances_are_derived_from_the_ledger_and_reversals_cancel_what_they_reverse(client, org_a):
    rows = {r["sku"]: r for r in get(client, org_a, "staff", "/inventory/balances").json()}
    assert rows["MILK"]["on_hand"] == "16"                                      # opening 10 + receipt 6; the -3 sale was reversed
    assert rows["EGGS"]["on_hand"] == "0" and rows["MILK"]["item_name"] == "Milk 2 L"
    assert list(rows) == sorted(rows)


def test_balances_can_be_paged_and_the_limits_are_enforced(client, org_a):
    assert [r["sku"] for r in get(client, org_a, "owner", "/inventory/balances", params={"limit": 2}).json()] == ["EGGS", "KIT-003"]
    assert [r["sku"] for r in get(client, org_a, "owner", "/inventory/balances", params={"limit": 2, "offset": 2}).json()] == ["KIT-004", "MILK"]
    for params in ({"limit": 0}, {"limit": 5000}, {"offset": -1}):
        assert get(client, org_a, "owner", "/inventory/balances", params=params).status_code == 422


def test_each_organisation_sees_only_its_own_stock(client, org_a, org_b, database):
    with connect(database[provision.APP]) as c, tenant_tx(c, org_b.tenant, org_b.users["owner"]):
        c.execute("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type) VALUES (%s,%s,'MILK','2026-10-24','receipt',100,'manual')",
                  (org_b.tenant, org_b.store))
    a = {r["sku"]: r["on_hand"] for r in get(client, org_a, "owner", "/inventory/balances").json()}
    b = {r["sku"]: r["on_hand"] for r in get(client, org_b, "owner", "/inventory/balances").json()}
    assert a["MILK"] == "16" and b["MILK"] == "116"
    assert [s["name"] for s in get(client, org_a, "owner", "/stores").json()] == ["Store A"]


def test_a_user_of_one_organisation_cannot_reach_the_other_by_any_route(client, org_a, org_b):
    attacker = {**org_a.headers("owner"), "X-Tenant-Id": str(org_b.tenant), "X-Store-Id": str(org_b.store)}
    for path in ("/stores", "/inventory/balances", "/audit-events", "/team/members"):
        assert client.get(path, headers=attacker).status_code == 403
    assert client.post("/scans/resolve", json={"value": "MILK"}, headers=attacker).status_code == 403


def test_the_stores_endpoint_reports_each_stores_time_zone_and_currency(client, org_a):
    assert get(client, org_a, "staff", "/stores").json() == [
        {"id": str(org_a.store), "name": "Store A", "timezone": "America/Toronto", "currency": "CAD"}]


# ---------------------------------------------------------------- barcode resolution (ADR 0005)

def scan(client, org, value, role="staff"):
    response = client.post("/scans/resolve", json={"value": value}, headers=org.headers(role, tenant=True, store=True))
    assert response.status_code == 200, response.text
    return response.json()


def test_a_scan_matches_by_sku_by_barcode_and_by_the_same_gtin_written_another_way(client, org_a):
    assert scan(client, org_a, "MILK")["skus"] == ["MILK"] and scan(client, org_a, "MILK")["matched_on"] == "sku"
    assert scan(client, org_a, "4006381333931\r\n")["matched_on"] == "barcode"
    upc_as_ean = scan(client, org_a, "0036000291452")
    assert (upc_as_ean["status"], upc_as_ean["skus"], upc_as_ean["matched_on"]) == ("match", ["EGGS"], "gtin")


def test_duplicate_barcodes_misreads_and_unknown_codes_are_reported_honestly(client, org_a):
    assert scan(client, org_a, "630001230012") | {"note": ""} == {"status": "ambiguous", "value": "630001230012", "skus": ["KIT-003", "KIT-004"],
                                                                  "matched_on": "barcode", "note": ""}
    assert scan(client, org_a, "4006381333932")["status"] == "invalid"
    assert scan(client, org_a, "zzz")["status"] == "not_found" and scan(client, org_a, "   ")["status"] == "empty"


def test_a_scan_in_one_organisation_does_not_find_the_others_products(client, org_a, org_b, database):
    with connect(database[provision.APP]) as c, tenant_tx(c, org_b.tenant, org_b.users["owner"]):
        c.execute("INSERT INTO products (tenant_id, store_id, sku, item_name, category, barcode, unit_price) VALUES (%s,%s,'ONLY-B','x','x','9780201379624',1)",
                  (org_b.tenant, org_b.store))
    assert scan(client, org_b, "9780201379624")["skus"] == ["ONLY-B"]
    assert scan(client, org_a, "9780201379624")["status"] == "not_found"


def test_scan_input_is_bounded(client, org_a):
    headers = org_a.headers("staff", tenant=True, store=True)
    assert client.post("/scans/resolve", json={"value": "x" * 65}, headers=headers).status_code == 422
    assert client.post("/scans/resolve", json={}, headers=headers).status_code == 422
    assert client.post("/scans/resolve", content=b"not json", headers={**headers, "Content-Type": "application/json"}).status_code == 422


# ---------------------------------------------------------------- audit trail

def test_the_audit_trail_lists_newest_first_with_the_request_that_caused_it(client, org_a):
    invite = client.post("/team/invitations", json={"email": "audit.trail@x.test", "role": "staff"}, headers=org_a.headers("owner", tenant=True))
    assert invite.status_code == 201
    events = get(client, org_a, "manager", "/audit-events", params={"kind": "events"}).json()
    assert events[0]["action"] == "team.invited" and events[0]["actor_user_id"] == str(org_a.users["owner"])
    assert events[0]["request_id"] == invite.headers["X-Request-Id"] and events[-1]["action"] == "tenant.created"
    assert get(client, org_a, "owner", "/audit-events", params={"limit": 1, "kind": "events"}).json()[0]["id"] == events[0]["id"]
    rows = get(client, org_a, "manager", "/audit-events", params={"kind": "rows", "request_id": invite.headers["X-Request-Id"], "detail": "true"}).json()
    assert {(r["action"], r["entity_type"]) for r in rows} >= {("row.insert", "invitations"), ("row.insert", "invitation_stores")}
    invited = next(r for r in rows if r["entity_type"] == "invitations")
    assert invited["before"] is None and invited["after"]["email"] == "audit.trail@x.test" and "token_hash" not in invited["after"]          # never the token
    assert invited["actor_user_id"] == str(org_a.users["owner"]) and "email" in invited["changes"]
