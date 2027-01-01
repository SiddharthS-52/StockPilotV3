"""the approval workflow

Revision ID: 0009
Revises: 0008
"""
from pathlib import Path

from alembic import op


def run(sql: str) -> None:
    """Send SQL straight to the driver: no bind-parameter parsing, so ':' and '%' in the SQL are left alone."""
    op.get_bind().connection.driver_connection.execute(sql)


revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parent.parent / "sql" / "0009_workflow.sql"


def upgrade() -> None:
    run(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    run("""
DROP INDEX IF EXISTS purchase_orders_one_per_workflow_item;
ALTER TABLE purchase_orders DROP COLUMN IF EXISTS workflow_item_id;
DROP TABLE IF EXISTS workflow_events, workflow_policies, workflow_items CASCADE;
DROP FUNCTION IF EXISTS workflow_items_guard();
""")
