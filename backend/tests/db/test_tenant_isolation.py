"""Plan step 2.3: tenants cannot see or touch each other, proven for EVERY tenant-scoped table.

The tests discover the tables from the database itself, so a table added later without row-level
security, or without seed data here, fails the build instead of silently leaking.
"""
from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import psycopg
import pytest

from app.persistence import provision
from app.persistence.db import connect, tenant_tx, user_tx
from tests.db.seed import seed_tenant

APP, WORKER, OWNER = provision.APP, provision.WORKER, provision.OWNER


@pytest.fixture(scope="module")
def two(database):
    return seed_tenant(database, "A"), seed_tenant(database, "B")


def tenant_tables(database) -> list[str]:
    with psycopg.connect(database["admin"]) as c:
        return sorted(r[0] for r in c.execute(
            "SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' AND column_name = 'tenant_id'").fetchall())


def count(conn, table: str) -> int:
    return conn.execute(f'SELECT count(*) AS n FROM "{table}"').fetchone()["n"]


# ---------------------------------------------------------------- structure, discovered from the catalog

def test_every_tenant_table_has_forced_row_level_security_and_a_tenant_policy(database):
    tables = tenant_tables(database)
    assert len(tables) >= 20
    with psycopg.connect(database["admin"]) as c:
        for table in tables:
            enabled, forced = c.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = %s::regclass", (f"public.{table}",)).fetchone()
            policies = c.execute("SELECT qual FROM pg_policies WHERE schemaname = 'public' AND tablename = %s", (table,)).fetchall()
            assert enabled and forced, f"{table}: row-level security must be enabled and forced"
            assert any("current_tenant()" in (p[0] or "") for p in policies), f"{table}: no policy on the tenant of the transaction"


def test_the_two_tables_without_a_tenant_column_are_protected_and_read_only_for_the_app(database):
    with psycopg.connect(database["admin"]) as c:
        for table in ("tenants", "users"):
            assert c.execute("SELECT relrowsecurity FROM pg_class WHERE oid = %s::regclass", (f"public.{table}",)).fetchone()[0]
    with connect(database[APP]) as c:
        for statement in ("INSERT INTO tenants (name) VALUES ('x')", "INSERT INTO users (external_subject) VALUES ('x')",
                          "UPDATE tenants SET name = 'x'", "DELETE FROM users"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(statement)


def test_the_seed_data_covers_every_tenant_table(database, two):
    """If someone adds a tenant table, this fails until the isolation tests are given rows for it."""
    a, _ = two
    with connect(database[APP]) as c, tenant_tx(c, a["tenant"], a["user"]):
        empty = [t for t in tenant_tables(database) if count(c, t) == 0]
    assert empty == [], f"seed.py has no rows for: {empty}"


# ---------------------------------------------------------------- reading

def test_without_a_tenant_context_the_app_sees_nothing_anywhere(database, two):
    with connect(database[APP]) as c:
        assert {t: count(c, t) for t in tenant_tables(database)} == {t: 0 for t in tenant_tables(database)}
        assert count(c, "tenants") == 0 and count(c, "users") == 0


@pytest.mark.parametrize("mine,theirs", [(0, 1), (1, 0)])
def test_each_tenant_sees_only_its_own_rows_in_every_table(database, two, mine, theirs):
    me, other = two[mine], two[theirs]
    with connect(database[APP]) as c:
        with tenant_tx(c, me["tenant"], me["user"]):
            for table in tenant_tables(database):
                foreign = c.execute(f'SELECT count(*) AS n FROM "{table}" WHERE tenant_id = %s', (other["tenant"],)).fetchone()["n"]
                assert foreign == 0, f"{table} leaks {other['label']}'s rows to {me['label']}"
                assert count(c, table) > 0
            assert [r["name"] for r in c.execute("SELECT name FROM tenants").fetchall()] == [f"Tenant {me['label']}"]
            assert [r["display_name"] for r in c.execute("SELECT display_name FROM users").fetchall()] == [me["label"]]


def test_the_same_sku_can_exist_in_two_tenants(database, two):
    for t in two:
        with connect(database[APP]) as c, tenant_tx(c, t["tenant"]):
            assert c.execute("SELECT count(*) AS n FROM products WHERE sku = 'MILK'").fetchone()["n"] == 1


def test_the_tenant_context_never_leaks_onto_a_reused_connection(database, two):
    a, b = two
    with connect(database[APP]) as c:
        for me in (a, b, a, b):
            with tenant_tx(c, me["tenant"]):
                assert {r["tenant_id"] for r in c.execute("SELECT tenant_id FROM products").fetchall()} == {me["tenant"]}
            assert count(c, "products") == 0
            assert c.execute("SELECT current_setting('app.tenant_id', true) AS t").fetchone()["t"] in (None, "")


def test_a_tenant_id_must_be_a_uuid_and_cannot_smuggle_sql(database):
    with connect(database[APP]) as c:
        for bad in ("x' OR '1'='1", "", None, "123"):
            with pytest.raises(ValueError):
                with tenant_tx(c, bad):
                    pass


# ---------------------------------------------------------------- writing

def test_a_tenant_cannot_write_rows_for_another_tenant_into_any_table(database, two):
    a, b = two
    with psycopg.connect(database["admin"]) as meta:
        for table in tenant_tables(database):
            cols = [r[0] for r in meta.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s "
                "AND is_identity = 'NO' ORDER BY ordinal_position", (table,)).fetchall()]
            names = ", ".join(f'"{c}"' for c in cols)
            copy = (f'INSERT INTO "{table}" ({names}) SELECT {names} FROM (SELECT (jsonb_populate_record(NULL::"{table}", '
                    f'to_jsonb(s) || jsonb_build_object(\'tenant_id\', %s::text))).* FROM "{table}" s LIMIT 1) r')
            with connect(database[APP]) as c:
                with tenant_tx(c, a["tenant"], a["user"]):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):          # RLS WITH CHECK, or no INSERT right at all
                        c.execute(copy, (b["tenant"],))


def test_a_tenant_cannot_update_or_delete_another_tenants_rows(database, two):
    a, b = two
    with connect(database[APP]) as c, tenant_tx(c, a["tenant"]):
        assert c.execute("UPDATE products SET unit_price = 1 WHERE tenant_id = %s", (b["tenant"],)).rowcount == 0
        assert c.execute("DELETE FROM suppliers WHERE tenant_id = %s", (b["tenant"],)).rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE products SET tenant_id = %s", (b["tenant"],))
    with connect(database[APP]) as c, tenant_tx(c, b["tenant"]):
        assert c.execute("SELECT unit_price FROM products WHERE sku = 'MILK'").fetchone()["unit_price"] == Decimal("5.49")


def rejected(conn, error, statement, params=()):
    """Run a statement that must fail, inside a savepoint so the surrounding transaction stays usable."""
    with pytest.raises(error):
        with conn.transaction():
            conn.execute(statement, params)


def test_composite_foreign_keys_stop_cross_tenant_and_cross_store_references(database, two):
    a, b = two
    fk = psycopg.errors.ForeignKeyViolation
    with connect(database[APP]) as c:
        with tenant_tx(c, a["tenant"]):
            c.execute("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%s,%s,'ONLYA','x','x',1)", (a["tenant"], a["store"]))
        with tenant_tx(c, b["tenant"]):                                           # B points at a SKU that only A has
            rejected(c, fk, "INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type) "
                            "VALUES (%s,%s,'ONLYA','2026-10-24','receipt',1,'manual')", (b["tenant"], b["store"]))
        with tenant_tx(c, a["tenant"]):                                           # A points at B's store
            rejected(c, fk, "INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%s,%s,'X','x','x',1)",
                     (a["tenant"], b["store"]))
            membership = c.execute("SELECT id FROM memberships").fetchone()["id"]
            rejected(c, fk, "INSERT INTO membership_stores (tenant_id, membership_id, store_id) VALUES (%s,%s,%s)",
                     (a["tenant"], membership, b["store"]))
            # and a reversal cannot reference another store's ledger entry id
            rejected(c, fk, "INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type, reverses_entry_id) "
                            "VALUES (%s,%s,'MILK','2026-10-25','receipt',-1,'reversal',999999)", (a["tenant"], a["store"]))


# ---------------------------------------------------------------- the role that works in the background

def test_the_worker_claims_jobs_of_every_tenant_but_reaches_data_only_through_a_tenant(database, two):
    a, b = two
    with connect(database[WORKER]) as c:
        assert {r["tenant_id"] for r in c.execute("SELECT tenant_id FROM jobs").fetchall()} >= {a["tenant"], b["tenant"]}
        assert count(c, "products") == 0 and count(c, "ledger_entries") == 0           # no tenant context, no data
        with tenant_tx(c, a["tenant"]):
            assert {r["tenant_id"] for r in c.execute("SELECT tenant_id FROM products").fetchall()} == {a["tenant"]}
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%s,%s,'W','x','x',1)", (b["tenant"], b["store"]))


def test_the_app_role_cannot_see_other_tenants_jobs(database, two):
    a, b = two
    with connect(database[APP]) as c, tenant_tx(c, a["tenant"]):
        assert {r["tenant_id"] for r in c.execute("SELECT tenant_id FROM jobs").fetchall()} == {a["tenant"]}


# ---------------------------------------------------------------- sign-up and membership

def test_only_the_two_bootstrap_functions_can_create_tenants_and_users_and_only_the_app_may_call_them(database):
    with connect(database[WORKER]) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT app_provision_user('s', 'e', 'n')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT app_create_tenant(%s, 't', 's', 'America/Toronto', 'CAD')", (uuid.uuid4(),))
    with connect(database[APP]) as c:
        with pytest.raises(psycopg.errors.RaiseException, match="unknown owner"):
            c.execute("SELECT app_create_tenant(%s, 't', 's', 'America/Toronto', 'CAD')", (uuid.uuid4(),))
        with pytest.raises(psycopg.errors.RaiseException, match="identity subject"):
            c.execute("SELECT app_provision_user('  ', 'e', 'n')")


def test_signing_up_creates_the_tenant_store_owner_membership_and_an_audit_record_atomically(database):
    t = seed_tenant(database, "C")
    with connect(database[APP]) as c, tenant_tx(c, t["tenant"], t["user"]):
        store = c.execute("SELECT name, timezone, currency FROM stores").fetchone()
        member = c.execute("SELECT role, user_id FROM memberships").fetchone()
        audit = c.execute("SELECT action, actor_user_id FROM audit_events WHERE action = 'tenant.created'").fetchone()
        changes = [(r["action"], r["entity_type"]) for r in c.execute("SELECT action, entity_type FROM audit_events WHERE action LIKE 'row.%' ORDER BY id").fetchall()][:3]
        links = count(c, "membership_stores")
    assert store == {"name": "Store C", "timezone": "America/Toronto", "currency": "CAD"}
    assert (member["role"], str(member["user_id"])) == ("owner", str(t["user"])) and links == 1
    assert (audit["action"], str(audit["actor_user_id"])) == ("tenant.created", str(t["user"]))
    assert changes == [("row.insert", "stores"), ("row.insert", "memberships"), ("row.insert", "membership_stores")]        # the database recorded the sign-up's rows too


def test_a_failed_signup_leaves_nothing_behind(database):
    with connect(database[APP]) as c:
        user = c.execute("SELECT app_provision_user('half', 'h@x.test', 'H') AS id").fetchone()["id"]
        with pytest.raises(psycopg.errors.Error):
            c.execute("SELECT app_create_tenant(%s, 'Half', 'Store', 'America/Toronto', 'DOLLARS')", (user,))          # bad currency
    with psycopg.connect(database["admin"]) as c:
        assert c.execute("SELECT count(*) FROM tenants WHERE name = 'Half'").fetchone()[0] == 0


def test_provisioning_the_same_identity_twice_gives_the_same_user(database):
    with connect(database[APP]) as c:
        first = c.execute("SELECT app_provision_user('same-sub', 'a@x.test', 'A') AS id").fetchone()["id"]
        second = c.execute("SELECT app_provision_user('same-sub', NULL, 'Renamed') AS id").fetchone()["id"]
    assert first == second
    with psycopg.connect(database["admin"]) as c:
        assert c.execute("SELECT email, display_name FROM users WHERE id = %s", (first,)).fetchone() == ("a@x.test", "Renamed")


def test_a_user_sees_their_own_memberships_in_every_tenant_but_nobody_elses(database, two):
    a, b = two
    with connect(database[APP]) as c:
        with user_tx(c, a["user"]):
            assert {str(r["tenant_id"]) for r in c.execute("SELECT tenant_id FROM memberships").fetchall()} == {str(a["tenant"])}
            assert count(c, "products") == 0                                          # knowing who you are opens no tenant data
            assert [r["display_name"] for r in c.execute("SELECT display_name FROM users").fetchall()] == ["A"]
        # a second membership for A's user in B's tenant, created by B's owner
        with tenant_tx(c, b["tenant"], b["user"]):
            c.execute("INSERT INTO memberships (tenant_id, user_id, role) VALUES (%s, %s, 'staff')", (b["tenant"], a["user"]))
        with user_tx(c, a["user"]):
            assert {str(r["tenant_id"]) for r in c.execute("SELECT tenant_id FROM memberships").fetchall()} == {str(a["tenant"]), str(b["tenant"])}
        with tenant_tx(c, a["tenant"], a["user"]):
            assert c.execute("DELETE FROM memberships WHERE tenant_id = %s", (b["tenant"],)).rowcount == 0   # cannot remove B's rows
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("INSERT INTO memberships (tenant_id, user_id, role) VALUES (%s, %s, 'owner')", (b["tenant"], a["user"]))
        with tenant_tx(c, b["tenant"], b["user"]):
            c.execute("DELETE FROM memberships WHERE role = 'staff'")
