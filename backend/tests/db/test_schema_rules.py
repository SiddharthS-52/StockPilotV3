"""The database enforces the rules of ADR 0003 and the domain, not only the application."""
from __future__ import annotations

import psycopg
import pytest

from app.persistence import provision
from app.persistence.db import connect, tenant_tx
from tests.db.seed import seed_tenant

APP, OWNER = provision.APP, provision.OWNER
Violation = psycopg.errors.IntegrityError


@pytest.fixture(scope="module")
def t(database):
    return seed_tenant(database, "R")


def attempt(database, t, sql, params=(), role=APP):
    """Run one statement in the tenant's context; the caller decides what must happen."""
    with connect(database[role]) as c, tenant_tx(c, t["tenant"], t["user"]):
        return c.execute(sql, params)


def ledger(t, **over):
    base = dict(tenant_id=t["tenant"], store_id=t["store"], sku="MILK", occurred_on="2026-10-25", kind="receipt",
                quantity_delta=1, source_type="manual")
    base.update(over)
    cols = ", ".join(base)
    return f"INSERT INTO ledger_entries ({cols}) VALUES ({', '.join(['%s'] * len(base))}) RETURNING id", tuple(base.values())


# ---------------------------------------------------------------- append-only

@pytest.mark.parametrize("table,update", [("ledger_entries", "quantity_delta = 99"), ("value_events", "new_value = 9"),
                                          ("lot_events", "detail = 'x'"), ("audit_events", "action = 'x'")])
def test_append_only_tables_refuse_update_delete_and_truncate_for_the_app(database, t, table, update):
    for sql in (f"UPDATE {table} SET {update}", f"DELETE FROM {table}", f"TRUNCATE {table}"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            attempt(database, t, sql)


@pytest.mark.parametrize("table,update", [("ledger_entries", "quantity_delta = 99"), ("value_events", "new_value = 9"),
                                          ("lot_events", "detail = 'x'"), ("audit_events", "action = 'x'")])
def test_even_the_schema_owner_cannot_rewrite_history(database, t, table, update):
    """A second line of defence: a trigger, so a privileged mistake or a rogue migration is also stopped."""
    for sql in (f"UPDATE {table} SET {update}", f"DELETE FROM {table}"):
        with connect(database[OWNER]) as c, tenant_tx(c, t["tenant"]):            # the owner is bound by row-level security too
            assert c.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] > 0
            with pytest.raises(psycopg.errors.IntegrityConstraintViolation, match="append-only"):
                c.execute(sql)
    for statement in (f"TRUNCATE {table}", f"TRUNCATE {table} CASCADE"):      # a table other tables reference is also protected by its foreign keys
        with connect(database[OWNER]) as c:
            with pytest.raises((psycopg.errors.IntegrityConstraintViolation, psycopg.errors.FeatureNotSupported)):
                c.execute(statement)


def test_a_correction_is_a_new_row_that_points_at_the_old_one(database, t):
    first = attempt(database, t, *ledger(t, sku="EGGS", kind="receipt", quantity_delta=4, source_type="manual")).fetchone()["id"]
    reversal = attempt(database, t, *ledger(t, sku="EGGS", kind="receipt", quantity_delta=-4, source_type="reversal",
                                            reverses_entry_id=first)).fetchone()["id"]
    assert reversal > first


# ---------------------------------------------------------------- ledger rules

@pytest.mark.parametrize("over,error", [
    (dict(kind="sale", quantity_delta=2), psycopg.errors.CheckViolation),                    # a sale cannot add stock
    (dict(kind="receipt", quantity_delta=-2), psycopg.errors.CheckViolation),                # a receipt cannot remove stock
    (dict(kind="waste", quantity_delta=1), psycopg.errors.CheckViolation),
    (dict(kind="bogus"), psycopg.errors.CheckViolation),
    (dict(source_type="bogus"), psycopg.errors.CheckViolation),
    (dict(sku="NOPE"), psycopg.errors.ForeignKeyViolation),
    (dict(kind="opening", quantity_delta=5, source_type="opening"), psycopg.errors.UniqueViolation),   # one opening per SKU
    (dict(quantity_delta=1.2345), None),                                                       # rounds to 3 decimals, never fails
])
def test_ledger_rules(database, t, over, error):
    if error is None:
        entry = attempt(database, t, *ledger(t, **over)).fetchone()["id"]
        row = attempt(database, t, "SELECT quantity_delta FROM ledger_entries WHERE id = %s", (entry,)).fetchone()
        assert str(row["quantity_delta"]) == "1.235"
        return
    with pytest.raises(error):
        attempt(database, t, *ledger(t, **over))


def test_an_entry_can_be_reversed_only_once(database, t):
    original = attempt(database, t, *ledger(t, sku="EGGS", quantity_delta=2, source_type="manual", source_ref="rev-test")).fetchone()["id"]
    attempt(database, t, *ledger(t, sku="EGGS", quantity_delta=-2, source_type="reversal", reverses_entry_id=original))
    with pytest.raises(psycopg.errors.UniqueViolation):
        attempt(database, t, *ledger(t, sku="EGGS", quantity_delta=-2, source_type="reversal", reverses_entry_id=original))


def test_the_same_source_reference_cannot_be_posted_twice_but_a_new_revision_can(database, t):
    sql = ledger(t, sku="EGGS", quantity_delta=3, source_type="invoice", source_ref="INV-77-L1")
    attempt(database, t, *sql)
    with pytest.raises(psycopg.errors.UniqueViolation):
        attempt(database, t, *sql)
    attempt(database, t, *ledger(t, sku="EGGS", quantity_delta=3, source_type="invoice", source_ref="INV-77-L1", source_revision=2))


def test_two_uploads_cannot_both_post_the_same_scope_and_revision(database, t):
    sql = ledger(t, sku="EGGS", kind="sale", quantity_delta=-1, source_type="daily_import", scope_key="daily_import:2026-10-26:EGGS:sale")
    attempt(database, t, *sql)
    with pytest.raises(psycopg.errors.UniqueViolation):
        attempt(database, t, *sql)
    attempt(database, t, *ledger(t, sku="EGGS", kind="sale", quantity_delta=-2, source_type="daily_import",
                                 scope_key="daily_import:2026-10-26:EGGS:sale", revision=2))


def test_an_opening_balance_can_never_be_a_reversal(database, t):
    with pytest.raises(psycopg.errors.CheckViolation):
        attempt(database, t, *ledger(t, sku="EGGS", kind="opening", quantity_delta=5, source_type="opening", reverses_entry_id=1))


# ---------------------------------------------------------------- catalogue and order rules

@pytest.mark.parametrize("sql,params,error", [
    ("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%(t)s,%(s)s,'F1','x','x',0)", {}, psycopg.errors.CheckViolation),
    ("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price, unit_cost) VALUES (%(t)s,%(s)s,'F2','x','x',1,-1)", {}, psycopg.errors.CheckViolation),
    ("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%(t)s,%(s)s,'  ','x','x',1)", {}, psycopg.errors.CheckViolation),
    ("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%(t)s,%(s)s,'MILK','x','x',1)", {}, psycopg.errors.UniqueViolation),
    ("INSERT INTO suppliers VALUES (%(t)s,%(s)s,'S9','x','Retail','0','1','10:00',0,1)", {}, psycopg.errors.CheckViolation),
    ("INSERT INTO suppliers VALUES (%(t)s,%(s)s,'S9','x','DSD','0','1','25:00',0,1)", {}, psycopg.errors.CheckViolation),
    ("INSERT INTO suppliers VALUES (%(t)s,%(s)s,'S9','x','DSD','0','1','10:00',0,22)", {}, psycopg.errors.CheckViolation),
    ("INSERT INTO suppliers VALUES (%(t)s,%(s)s,'S1','dup','DSD','0','1','10:00',0,1)", {}, psycopg.errors.UniqueViolation),
    ("INSERT INTO policies VALUES (%(t)s,%(s)s,'Bad',6,3,12,2,0.3,1,3,0.2)", {}, psycopg.errors.CheckViolation),          # low > target
    ("INSERT INTO policies VALUES (%(t)s,%(s)s,'Bad',3,6,12,2,0.04,1,3,0.2)", {}, psycopg.errors.CheckViolation),         # margin 4%
    ("INSERT INTO supplier_items VALUES (%(t)s,%(s)s,'S1','Z','MILK',0,1,1)", {}, psycopg.errors.CheckViolation),         # case pack 0
    ("INSERT INTO purchase_orders VALUES (%(t)s,%(s)s,'PO-2','S1','2026-10-23','2026-10-24','Draft','')", {}, psycopg.errors.UniqueViolation),   # a draft already exists
    ("INSERT INTO purchase_orders VALUES (%(t)s,%(s)s,'PO-3','S1','2026-10-23','2026-10-24','Maybe','')", {}, psycopg.errors.CheckViolation),
    ("INSERT INTO purchase_order_lines VALUES (%(t)s,%(s)s,'PO-1','EGGS',10,0,4,6)", {}, psycopg.errors.CheckViolation),    # not whole cases
    ("INSERT INTO invoices (tenant_id, store_id, invoice_id, supplier_id, invoice_no, invoice_date, source_name) VALUES (%(t)s,%(s)s,'INV-2','S1','1042','2026-10-23','x')", {}, psycopg.errors.UniqueViolation),
    ("INSERT INTO invoice_lines (tenant_id, store_id, line_id, invoice_id, line_no, supplier_sku, description, qty_billed, unit_cost) VALUES (%(t)s,%(s)s,'L9','INV-1',2,'x','x',-1,1)", {}, psycopg.errors.CheckViolation),
    ("INSERT INTO inventory_lots (tenant_id, store_id, lot_id, sku, received_on, best_before, units, source_type) VALUES (%(t)s,%(s)s,'L-BAD','MILK','2026-10-23','2026-10-01',1,'x')", {}, psycopg.errors.CheckViolation),
    ("INSERT INTO value_events (tenant_id, store_id, attribute, sku, effective_on, new_value, source_type, actor_label) VALUES (%(t)s,%(s)s,'unit_cost','MILK','2026-10-24',4,'manual','  ')", {}, psycopg.errors.CheckViolation),   # an actor is mandatory
    ("INSERT INTO counts (tenant_id, store_id, sku, counted_on, expected, counted) VALUES (%(t)s,%(s)s,'MILK','2026-10-24',5,-1)", {}, psycopg.errors.CheckViolation),
])
def test_domain_rules_are_enforced_by_the_database(database, t, sql, params, error):
    with connect(database[APP]) as c, tenant_tx(c, t["tenant"], t["user"]):
        with pytest.raises(error):
            c.execute(sql, {"t": t["tenant"], "s": t["store"], **params})


def test_store_settings_are_validated(database):
    with connect(database[APP]) as c:
        user = c.execute("SELECT app_provision_user('cfg', 'c@x.test', 'C') AS id").fetchone()["id"]
        for tz, currency, rollover in (("", "CAD", "00:00"), ("America/Toronto", "DOLLARS", "00:00"), ("America/Toronto", "CAD", "13:00")):
            with pytest.raises(psycopg.errors.Error):
                c.execute("SELECT app_create_tenant(%s, 'T', 'S', %s, %s, %s::time)", (user, tz, currency, rollover))
        ok = c.execute("SELECT app_create_tenant(%s, 'Lower', 'S', 'America/Vancouver', 'usd') AS id", (user,)).fetchone()["id"]
    with psycopg.connect(database["admin"]) as c:
        assert c.execute("SELECT count(*) FROM tenants WHERE name = 'T'").fetchone()[0] == 0
        assert c.execute("SELECT currency FROM stores WHERE tenant_id = %s", (ok,)).fetchone()[0] == "USD"        # normalised
