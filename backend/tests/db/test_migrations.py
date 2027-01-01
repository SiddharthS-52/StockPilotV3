"""Plan step 2.2: the schema is created by versioned migrations, run as the schema owner, reversibly."""
from __future__ import annotations

import psycopg
import pytest

from app.persistence import migrate, provision

EXPECTED_TABLES = {
    "tenants", "stores", "users", "memberships", "membership_stores", "audit_events", "idempotency_keys", "jobs",
    "products", "suppliers", "supplier_items", "policies", "import_batches", "ledger_entries", "counts",
    "sales_complete_days", "inventory_lots", "lot_events", "value_events", "purchase_orders", "purchase_order_lines",
    "invoices", "invoice_lines", "quarantine_items", "markdown_labels", "invitations", "invitation_stores",
    "analysis_runs", "analysis_tables", "recommendations", "workflow_items", "workflow_events", "workflow_policies"}


def tables(conninfo: str) -> set[str]:
    with psycopg.connect(conninfo) as c:
        return {r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()}


def test_the_migrations_create_every_table_and_record_the_version(database):
    names = tables(database[provision.OWNER])
    assert EXPECTED_TABLES <= names and names - EXPECTED_TABLES == {"alembic_version"}
    with psycopg.connect(database[provision.OWNER]) as c:
        assert c.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0010"


def test_a_migration_is_reversible_and_repeatable(fresh_database):
    owner = fresh_database[provision.OWNER]
    migrate.upgrade(owner)
    assert EXPECTED_TABLES <= tables(owner)
    migrate.downgrade(owner, "0009")                                       # the row-audit migration alone
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE '%_audit'").fetchone()[0] == 0
    migrate.upgrade(owner)
    migrate.downgrade(owner, "0008")                                       # the workflow migration alone
    assert not {"workflow_items", "workflow_events", "workflow_policies"} & tables(owner) and "analysis_runs" in tables(owner)
    migrate.upgrade(owner)
    migrate.downgrade(owner, "0007")                                       # the analysis migration alone
    assert not {"analysis_runs", "analysis_tables", "recommendations"} & tables(owner) and "jobs" in tables(owner)
    migrate.upgrade(owner)
    migrate.downgrade(owner, "0004")                                       # the jobs migration alone
    with psycopg.connect(owner) as c:
        assert "lease" not in {r[0] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'jobs'").fetchall()}
        assert c.execute("SELECT count(*) FROM pg_proc WHERE proname = 'app_retry_job'").fetchone()[0] == 0
    migrate.upgrade(owner)
    migrate.downgrade(owner, "0003")
    assert "invitations" not in tables(owner) and "invoices" in tables(owner)
    migrate.downgrade(owner, "0001")
    names = tables(owner)
    assert "tenants" in names and "ledger_entries" not in names and "invoices" not in names
    migrate.downgrade(owner)
    assert tables(owner) == {"alembic_version"}
    migrate.upgrade(owner)                                                  # and forward again
    assert EXPECTED_TABLES <= tables(owner)


def test_running_the_migrations_twice_changes_nothing(fresh_database):
    owner = fresh_database[provision.OWNER]
    migrate.upgrade(owner)
    migrate.upgrade(owner)
    assert EXPECTED_TABLES <= tables(owner)


def test_no_database_role_is_a_superuser_or_bypasses_row_level_security(database):
    with psycopg.connect(database["admin"]) as c:
        rows = c.execute("SELECT rolname, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname = ANY(%s)",
                         (list(provision.ROLES),)).fetchall()
    assert len(rows) == 3
    assert all(not (r[1] or r[2] or r[3] or r[4]) for r in rows), rows


def test_the_application_roles_own_nothing(database):
    with psycopg.connect(database["admin"]) as c:
        owners = {r[0] for r in c.execute("SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname = 'public'").fetchall()}
        function_owners = {r[0] for r in c.execute(
            "SELECT DISTINCT pg_get_userbyid(proowner) FROM pg_proc WHERE pronamespace = 'public'::regnamespace").fetchall()}
    assert owners == {provision.OWNER} and function_owners == {provision.OWNER}


def test_the_app_role_cannot_change_the_schema(database):
    with psycopg.connect(database[provision.APP], autocommit=True) as c:
        for statement in ("CREATE TABLE sneaky (id int)", "DROP TABLE products", "ALTER TABLE products DISABLE ROW LEVEL SECURITY",
                          "CREATE POLICY p ON products USING (true)"):
            with pytest.raises(psycopg.errors.Error):
                c.execute(statement)
