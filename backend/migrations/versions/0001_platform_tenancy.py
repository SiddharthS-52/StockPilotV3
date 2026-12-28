"""platform tables, tenant context, tenant bootstrap

Revision ID: 0001
Revises: None
"""
from pathlib import Path

from alembic import op


def run(sql: str) -> None:
    """Send SQL straight to the driver: no bind-parameter parsing, so ':' and '%' in the SQL are left alone."""
    op.get_bind().connection.driver_connection.execute(sql)

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parent.parent / "sql" / "0001_platform_tenancy.sql"


def upgrade() -> None:
    run(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    run("""
DROP FUNCTION IF EXISTS app_create_tenant(uuid, text, text, text, text, time);
DROP FUNCTION IF EXISTS app_provision_user(text, text, text);
DROP TABLE IF EXISTS jobs, idempotency_keys, audit_events, membership_stores, memberships, users, stores, tenants CASCADE;
DROP FUNCTION IF EXISTS forbid_mutation();
DROP FUNCTION IF EXISTS current_app_user();
DROP FUNCTION IF EXISTS current_tenant();
""")
