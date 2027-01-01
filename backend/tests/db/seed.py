"""Representative rows for EVERY tenant-scoped table, so isolation tests can prove each one."""
from __future__ import annotations

import uuid
from datetime import date

from psycopg.types.json import Jsonb

from app.persistence import provision
from app.persistence.db import connect, tenant_tx

OPEN, D1 = date(2026, 10, 22), date(2026, 10, 23)


def seed_tenant(urls: dict, label: str) -> dict:
    """Sign up a user with a tenant and fill every table the tenant owns. Returns the ids."""
    with connect(urls[provision.APP]) as c:
        user = c.execute("SELECT app_provision_user(%s, %s, %s) AS id", (f"sub-{label}-{uuid.uuid4().hex[:6]}", f"{label}@x.test", label)).fetchone()["id"]
        tenant = c.execute("SELECT app_create_tenant(%s, %s, %s, 'America/Toronto', 'CAD') AS id", (user, f"Tenant {label}", f"Store {label}")).fetchone()["id"]
        with tenant_tx(c, tenant, user):
            store = c.execute("SELECT id FROM stores").fetchone()["id"]
            q = lambda sql, *p: c.execute(sql, p)
            for sku, price, cost in (("MILK", "5.49", "4.30"), ("EGGS", "5.99", "4.50")):
                q("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price, unit_cost) VALUES (%s,%s,%s,%s,'Dairy',%s,%s)",
                  tenant, store, sku, sku.title(), price, cost)
            q("INSERT INTO suppliers VALUES (%s,%s,'S1','Supplier One','Wholesale','0,3','2,5','15:00',100,2)", tenant, store)
            q("INSERT INTO supplier_items VALUES (%s,%s,'S1','S1-MILK','MILK',6,25.80,1)", tenant, store)
            q("INSERT INTO policies VALUES (%s,%s,'Dairy',3,6,12,2,0.30,1,3,0.35)", tenant, store)
            batch = q("INSERT INTO import_batches (tenant_id, store_id, source_type, idempotency_key) VALUES (%s,%s,'pos_daily','k1') RETURNING id", tenant, store).fetchone()["id"]
            opening = q("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type) VALUES (%s,%s,'MILK',%s,'opening',10,'opening') RETURNING id", tenant, store, OPEN).fetchone()["id"]
            receipt = q("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, unit_cost, source_type, source_ref) VALUES (%s,%s,'MILK',%s,'receipt',6,4.30,'invoice','L1') RETURNING id", tenant, store, D1).fetchone()["id"]
            q("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, unit_price, source_type, batch_id, scope_key) VALUES (%s,%s,'MILK',%s,'sale',-3,5.49,'daily_import',%s,'daily_import:2026-10-23:MILK:sale')", tenant, store, D1, batch)
            q("INSERT INTO counts (tenant_id, store_id, sku, counted_on, expected, counted, entry_id) VALUES (%s,%s,'MILK',%s,13,12,%s)", tenant, store, D1, opening)
            q("INSERT INTO sales_complete_days VALUES (%s,%s,%s)", tenant, store, OPEN)
            q("INSERT INTO inventory_lots (tenant_id, store_id, lot_id, sku, received_on, best_before, units, source_type, receipt_entry_id) VALUES (%s,%s,'LOT-1','MILK',%s,'2026-10-30',6,'invoice',%s)", tenant, store, D1, receipt)
            q("INSERT INTO lot_events (tenant_id, store_id, lot_id, event) VALUES (%s,%s,'LOT-1','created')", tenant, store)
            q("INSERT INTO value_events (tenant_id, store_id, attribute, sku, effective_on, new_value, source_type, actor_label) VALUES (%s,%s,'unit_cost','MILK',%s,4.30,'opening','migration')", tenant, store, OPEN)
            q("INSERT INTO purchase_orders VALUES (%s,%s,'PO-1','S1',%s,%s,'Draft','')", tenant, store, D1, D1)
            q("INSERT INTO purchase_order_lines VALUES (%s,%s,'PO-1','MILK',12,0,4.30,6)", tenant, store)
            q("INSERT INTO invoices (tenant_id, store_id, invoice_id, supplier_id, invoice_no, invoice_date, source_name, order_id) VALUES (%s,%s,'INV-1','S1','1042',%s,'f.csv','PO-1')", tenant, store, D1)
            q("INSERT INTO invoice_lines (tenant_id, store_id, line_id, invoice_id, line_no, supplier_sku, description, sku, qty_billed, unit_cost) VALUES (%s,%s,'L1','INV-1',1,'S1-MILK','Milk','MILK',6,4.30)", tenant, store)
            q("INSERT INTO quarantine_items (tenant_id, store_id, issue_id, issue_type, day, reported_qty) VALUES (%s,%s,'DQ-1','unidentified_sale',%s,2)", tenant, store, D1)
            q("INSERT INTO markdown_labels VALUES (%s,%s,'MARK-1',%s,'MILK','LOT-1',5.49,4.12,2,'Label prepared','')", tenant, store, D1)
            q("INSERT INTO idempotency_keys (tenant_id, key, request_hash, response) VALUES (%s,'idem-1','h',%s)", tenant, Jsonb({"ok": True}))
            q("INSERT INTO jobs (tenant_id, store_id, kind, payload) VALUES (%s,%s,'noop',%s)", tenant, store, Jsonb({}))
            run = q("INSERT INTO analysis_runs (tenant_id, store_id, as_of, now_hour, now_minute, engine_version, input_fingerprint, sku_count, duration_ms, summary, quality) "
                    "VALUES (%s,%s,%s,9,0,'seed',%s,1,1,%s,%s) RETURNING id", tenant, store, D1, "a" * 64, Jsonb({}), Jsonb({})).fetchone()["id"]
            q("INSERT INTO analysis_tables (tenant_id, store_id, run_id, name, columns, dtypes, rows, row_count) VALUES (%s,%s,%s,'skus',%s,%s,%s,0)",
              tenant, store, run, Jsonb([]), Jsonb({}), Jsonb([]))
            q("INSERT INTO recommendations (tenant_id, store_id, run_id, kind, subject_key, title, priority, payload) VALUES (%s,%s,%s,'reorder','S1:MILK','Order milk',1,%s)",
              tenant, store, run, Jsonb({}))
            item = q("INSERT INTO workflow_items (tenant_id, store_id, kind, title, payload, created_by) VALUES (%s,%s,'purchase_order','Order milk',%s,%s) RETURNING id",
                     tenant, store, Jsonb({}), user).fetchone()["id"]
            q("INSERT INTO workflow_events (tenant_id, store_id, item_id, action, to_state) VALUES (%s,%s,%s,'create','draft')", tenant, store, item)
            q("INSERT INTO workflow_policies (tenant_id, store_id, weekly_budget) VALUES (%s,%s,1000)", tenant, store)
            inv = q("INSERT INTO invitations (tenant_id, email, role, token_hash, expires_at, created_by) VALUES (%s,%s,'staff',%s,now() + interval '7 days',%s) RETURNING id",
                    tenant, f"invitee-{label.lower()}@x.test", uuid.uuid4().hex, user).fetchone()["id"]
            q("INSERT INTO invitation_stores VALUES (%s,%s,%s)", tenant, inv, store)
    return {"user": user, "tenant": tenant, "store": store, "label": label}
