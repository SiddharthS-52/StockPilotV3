"""Step 3.3: the database records every change to business state, with the row before and after, who did it and under which request."""
from __future__ import annotations

import uuid
from datetime import date

import psycopg
import pytest

from app.observability import context as obs
from app.persistence import provision
from app.persistence.db import connect, tenant_tx
from tests.db.test_jobs import Org

AUDITED = ["stores", "memberships", "membership_stores", "invitations", "invitation_stores", "products", "suppliers", "supplier_items", "policies",
           "sales_complete_days", "inventory_lots", "quarantine_items", "purchase_orders", "purchase_order_lines", "invoices", "invoice_lines", "counts",
           "markdown_labels", "workflow_policies"]


@pytest.fixture(scope="module")
def org(database):
    o = Org(database)
    yield o
    o.close()


def run(org, sql, *params, request_id=None, origin=None):
    """Execute one statement in the tenant's transaction under a request id; returns the audit rows that request produced."""
    rid = request_id or f"aud-{uuid.uuid4().hex[:10]}"
    token = obs.start(request_id=None if origin else rid, origin_request_id=origin)
    try:
        with tenant_tx(org.app, org.tenant, org.user):
            org.app.execute(sql, params)
    finally:
        obs.reset(token)
    return org.sql("SELECT * FROM audit_events WHERE tenant_id = %s AND request_id = %s ORDER BY id", org.tenant, origin or rid)


T, S = "{t}", "{s}"
SETUP = [  # parents the scenarios need (each is itself audited, which is fine)
    "INSERT INTO suppliers (tenant_id, store_id, supplier_id, supplier_name, supplier_type, order_weekdays, delivery_weekdays, order_cutoff, minimum_order, lead_days) "
    "VALUES ({t},{s},'AU-S1','Audit Supplier','Wholesale','0,3','2,5','15:00',100,2)",
    "INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES ({t},{s},'AU-P1','Audit Product','Dry',5)",
]

# table: (insert, update, expected entity id, a column the update changes, delete or None)
SCENARIOS = {
    "products": ("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES ({t},{s},'AU-P2','Second','Dry',5)",
                 "UPDATE products SET unit_price = 6 WHERE store_id = {s} AND sku = 'AU-P2'", "AU-P2", "unit_price", "DELETE FROM products WHERE store_id = {s} AND sku = 'AU-P2'"),
    "suppliers": ("INSERT INTO suppliers (tenant_id, store_id, supplier_id, supplier_name, supplier_type, order_weekdays, delivery_weekdays, order_cutoff, minimum_order, lead_days) "
                  "VALUES ({t},{s},'AU-S2','Second','DSD','1','2','12:00',0,1)", "UPDATE suppliers SET lead_days = 3 WHERE store_id = {s} AND supplier_id = 'AU-S2'",
                  "AU-S2", "lead_days", "DELETE FROM suppliers WHERE store_id = {s} AND supplier_id = 'AU-S2'"),
    "supplier_items": ("INSERT INTO supplier_items (tenant_id, store_id, supplier_id, supplier_sku, sku, case_pack, preferred) VALUES ({t},{s},'AU-S1','AU-X1','AU-P1',6,1)",
                       "UPDATE supplier_items SET case_pack = 12 WHERE store_id = {s} AND supplier_sku = 'AU-X1'", "AU-S1:AU-X1", "case_pack",
                       "DELETE FROM supplier_items WHERE store_id = {s} AND supplier_sku = 'AU-X1'"),
    "policies": ("INSERT INTO policies VALUES ({t},{s},'AuCat',3,6,12,2,0.30,0,3,0.35)", "UPDATE policies SET lead_days = 5 WHERE store_id = {s} AND category = 'AuCat'",
                 "AuCat", "lead_days", "DELETE FROM policies WHERE store_id = {s} AND category = 'AuCat'"),
    "sales_complete_days": ("INSERT INTO sales_complete_days VALUES ({t},{s},'2026-10-01')", None, "2026-10-01", None, "DELETE FROM sales_complete_days WHERE store_id = {s}"),
    "inventory_lots": ("INSERT INTO inventory_lots (tenant_id, store_id, lot_id, sku, received_on, best_before, units, source_type) VALUES ({t},{s},'AU-LOT1','AU-P1','2026-10-01','2026-10-20',6,'manual')",
                       "UPDATE inventory_lots SET status = 'voided' WHERE store_id = {s} AND lot_id = 'AU-LOT1'", "AU-LOT1", "status", None),
    "quarantine_items": ("INSERT INTO quarantine_items (tenant_id, store_id, issue_id, issue_type, day, reported_qty) VALUES ({t},{s},'AU-Q1','unidentified_sale','2026-10-01',2)",
                         "UPDATE quarantine_items SET status = 'resolved', resolution = 'matched' WHERE store_id = {s} AND issue_id = 'AU-Q1'", "AU-Q1", "status", None),
    "purchase_orders": ("INSERT INTO purchase_orders (tenant_id, store_id, order_id, supplier_id, created_on, delivery_on, status) VALUES ({t},{s},'AU-PO1','AU-S1','2026-10-01','2026-10-03','Placed')",
                        "UPDATE purchase_orders SET status = 'Cancelled' WHERE store_id = {s} AND order_id = 'AU-PO1'", "AU-PO1", "status", None),
    "purchase_order_lines": ("INSERT INTO purchase_order_lines (tenant_id, store_id, order_id, sku, qty_ordered, unit_cost, case_pack) VALUES ({t},{s},'AU-PO1','AU-P1',6,2,6)",
                             "UPDATE purchase_order_lines SET qty_received = 6 WHERE store_id = {s} AND order_id = 'AU-PO1'", "AU-PO1:AU-P1", "qty_received", None),
    "invoices": ("INSERT INTO invoices (tenant_id, store_id, invoice_id, supplier_id, invoice_no, invoice_date, source_name) VALUES ({t},{s},'AU-INV1','AU-S1','1001','2026-10-01','f.csv')",
                 "UPDATE invoices SET status = 'Cancelled' WHERE store_id = {s} AND invoice_id = 'AU-INV1'", "AU-INV1", "status", None),
    "invoice_lines": ("INSERT INTO invoice_lines (tenant_id, store_id, line_id, invoice_id, line_no, supplier_sku, description, qty_billed, unit_cost) VALUES ({t},{s},'AU-IL1','AU-INV1',1,'X','d',1,1)",
                      "UPDATE invoice_lines SET match_note = 'checked' WHERE store_id = {s} AND line_id = 'AU-IL1'", "AU-IL1", "match_note", None),
    "counts": ("INSERT INTO counts (tenant_id, store_id, sku, counted_on, expected, counted) VALUES ({t},{s},'AU-P1','2026-10-01',5,4)",
               "UPDATE counts SET counted = 3 WHERE store_id = {s} AND sku = 'AU-P1'", None, "counted", None),
    "markdown_labels": ("INSERT INTO markdown_labels (tenant_id, store_id, markdown_id, day, sku, lot_id, old_price, new_price, qty_eligible) VALUES ({t},{s},'AU-M1','2026-10-01','AU-P1','AU-LOT1',5,4,2)",
                        None, "AU-M1", None, None),                                            # labels are insert-only for the application
    "workflow_policies": ("INSERT INTO workflow_policies (tenant_id, store_id, weekly_budget) VALUES ({t},{s},500)",
                          "UPDATE workflow_policies SET weekly_budget = 900 WHERE store_id = {s}", "{s}", "weekly_budget", None),
    "stores": (None, "UPDATE stores SET name = 'Renamed store' WHERE id = {s}", "{s}", "name", None),
}


@pytest.fixture(scope="module")
def ready(org):
    for statement in SETUP:
        run(org, statement.format(t=f"'{org.tenant}'", s=f"'{org.store}'"))
    return org


def fmt(sql, org):
    return sql.format(t=f"'{org.tenant}'", s=f"'{org.store}'") if sql else None


@pytest.mark.parametrize("table", list(SCENARIOS))
def test_a_change_to_each_business_table_is_recorded_with_before_after_actor_and_request(ready, table):
    org = ready
    insert, update, entity, column, delete = SCENARIOS[table]
    expected = entity.format(s=org.store) if entity else None
    if insert:
        rid = f"aud-{table}-insert"
        [event] = [e for e in run(org, fmt(insert, org), request_id=rid) if e["entity_type"] == table]
        assert (event["action"], event["before_json"], event["request_id"], str(event["actor_user_id"]), str(event["tenant_id"])) == ("row.insert", None, rid, str(org.user), str(org.tenant))
        assert event["after_json"] and (expected is None or event["entity_id"] == expected)
        assert str(event["store_id"]) == (str(org.store) if "store_id" in event["after_json"] else "None")              # the store travels with the event
        expected = expected or event["entity_id"]
    if update:
        rid = f"aud-{table}-update"
        [event] = [e for e in run(org, fmt(update, org), request_id=rid) if e["entity_type"] == table]
        assert (event["action"], event["entity_id"], event["request_id"], str(event["actor_user_id"])) == ("row.update", expected, rid, str(org.user))
        assert event["before_json"][column] != event["after_json"][column]
        same = {k for k in event["before_json"] if event["before_json"][k] == event["after_json"].get(k)}
        assert same and column not in same and event["before_json"]["tenant_id"] == str(org.tenant)
    if delete:
        rid = f"aud-{table}-delete"
        [event] = [e for e in run(org, fmt(delete, org), request_id=rid) if e["entity_type"] == table]
        assert (event["action"], event["after_json"], event["request_id"]) == ("row.delete", None, rid) and event["before_json"]


def test_every_audited_table_has_its_trigger_and_nothing_else_has_one(database):
    with psycopg.connect(database["admin"]) as c:
        found = sorted(r[0] for r in c.execute("SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid WHERE t.tgname LIKE '%\\_audit' AND NOT t.tgisinternal").fetchall())
    assert found == sorted(AUDITED)


def test_the_membership_lifecycle_is_recorded_including_removal(ready, database):
    org = ready
    with psycopg.connect(database["admin"]) as admin:
        user = admin.execute("INSERT INTO users (external_subject, email, display_name) VALUES (%s, %s, 'Aud Member') RETURNING id", (f"sub-{uuid.uuid4().hex}", "aud.member@x.test")).fetchone()[0]
        admin.commit()
    member = uuid.uuid4()
    run(org, f"INSERT INTO memberships (id, tenant_id, user_id, role) VALUES ('{member}','{org.tenant}','{user}','staff')", request_id="aud-m-1")
    run(org, f"INSERT INTO membership_stores VALUES ('{org.tenant}','{member}','{org.store}')", request_id="aud-m-2")
    run(org, f"UPDATE memberships SET role = 'manager' WHERE id = '{member}'", request_id="aud-m-3")
    run(org, f"DELETE FROM membership_stores WHERE membership_id = '{member}'", request_id="aud-m-4")
    run(org, f"DELETE FROM memberships WHERE id = '{member}'", request_id="aud-m-5")
    history = org.sql("SELECT action, entity_type, entity_id, before_json, after_json FROM audit_events WHERE tenant_id = %s AND entity_id LIKE %s ORDER BY id", org.tenant, f"{member}%")
    assert [(h["action"], h["entity_type"]) for h in history] == [("row.insert", "memberships"), ("row.insert", "membership_stores"), ("row.update", "memberships"),
                                                                   ("row.delete", "membership_stores"), ("row.delete", "memberships")]
    assert history[1]["entity_id"] == f"{member}:{org.store}" and (history[2]["before_json"]["role"], history[2]["after_json"]["role"]) == ("staff", "manager")


def test_the_invitation_token_hash_is_never_copied_into_the_trail(ready):
    org = ready
    invitation = uuid.uuid4()
    run(org, f"INSERT INTO invitations (id, tenant_id, email, role, token_hash, expires_at, created_by) VALUES ('{invitation}','{org.tenant}','aud@x.test','staff','SECRET-HASH-VALUE', now() + interval '1 day','{org.user}')", request_id="aud-inv-1")
    run(org, f"UPDATE invitations SET accepted_by = '{org.user}', accepted_at = now() WHERE id = '{invitation}'", request_id="aud-inv-2")
    rows = org.sql("SELECT before_json, after_json FROM audit_events WHERE entity_type = 'invitations' AND entity_id = %s", str(invitation))
    assert len(rows) == 2 and "SECRET-HASH-VALUE" not in str(rows) and all("token_hash" not in (r["after_json"] or {}) and "token_hash" not in (r["before_json"] or {}) for r in rows)
    assert rows[0]["after_json"]["email"] == "aud@x.test"


def test_an_update_that_changes_nothing_leaves_no_event_and_a_rolled_back_change_leaves_none_either(ready):
    org = ready
    assert [e for e in run(org, "UPDATE products SET item_name = item_name WHERE sku = 'AU-P1'", request_id="aud-noop") if e["entity_type"] == "products"] == []
    token = obs.start(request_id="aud-rollback")
    try:
        with pytest.raises(RuntimeError):
            with tenant_tx(org.app, org.tenant, org.user):
                org.app.execute("UPDATE products SET unit_price = 99 WHERE sku = 'AU-P1'")
                raise RuntimeError("abort")
    finally:
        obs.reset(token)
    assert org.sql("SELECT count(*) AS n FROM audit_events WHERE request_id = 'aud-rollback'")[0]["n"] == 0
    assert org.sql("SELECT unit_price FROM products WHERE sku = 'AU-P1' AND store_id = %s", org.store)[0]["unit_price"] != 99


def test_histories_that_are_already_append_only_are_not_repeated_in_the_trail(ready):
    org = ready
    events = run(org, f"INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type) VALUES ('{org.tenant}','{org.store}','AU-P1','2026-10-01','opening',5,'opening')",
                 request_id="aud-ledger")
    assert events == []
    run(org, f"INSERT INTO value_events (tenant_id, store_id, attribute, sku, effective_on, new_value, source_type, actor_label) VALUES ('{org.tenant}','{org.store}','unit_cost','AU-P1','2026-10-01',3,'manual','t')", request_id="aud-value")
    assert org.sql("SELECT count(*) AS n FROM audit_events WHERE request_id IN ('aud-ledger', 'aud-value')")[0]["n"] == 0


def test_a_background_job_records_the_request_that_queued_it(ready):
    org = ready
    events = run(org, "UPDATE products SET unit_price = 7 WHERE sku = 'AU-P1'", origin="req-that-queued-it")
    assert [e["entity_type"] for e in events] == ["products"] and events[0]["request_id"] == "req-that-queued-it"


def test_the_trail_cannot_be_read_or_edited_across_tenants_or_by_the_app(ready, database):
    org = ready
    other = Org(database)
    try:
        with tenant_tx(other.app, other.tenant, other.user):
            assert other.app.execute("SELECT count(*) AS n FROM audit_events WHERE entity_id LIKE 'AU-%'").fetchone()["n"] == 0
        with connect(database[provision.APP]) as c, tenant_tx(c, org.tenant, org.user):
            for statement in ("UPDATE audit_events SET action = 'x'", "DELETE FROM audit_events"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                    c.execute(statement)
    finally:
        other.close()


def test_changes_made_without_a_request_still_have_an_actor_and_no_invented_request_id(ready):
    org = ready
    with tenant_tx(org.app, org.tenant, org.user):
        org.app.execute("UPDATE products SET unit_price = 8 WHERE sku = 'AU-P1' AND store_id = %s", (org.store,))
    [event] = org.sql("SELECT * FROM audit_events WHERE tenant_id = %s AND entity_type = 'products' AND entity_id = 'AU-P1' AND after_json->>'unit_price' = '8.0000'", org.tenant)
    assert str(event["actor_user_id"]) == str(org.user) and event["request_id"] is None
