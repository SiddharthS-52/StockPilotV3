"""row-level audit of business state

Revision ID: 0010
Revises: 0009
"""
from pathlib import Path

from alembic import op


def run(sql: str) -> None:
    """Send SQL straight to the driver: no bind-parameter parsing, so ':' and '%' in the SQL are left alone."""
    op.get_bind().connection.driver_connection.execute(sql)


revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parent.parent / "sql" / "0010_row_audit.sql"
TABLES = ("stores", "memberships", "membership_stores", "invitations", "invitation_stores", "products", "suppliers", "supplier_items", "policies",
          "sales_complete_days", "inventory_lots", "quarantine_items", "purchase_orders", "purchase_order_lines", "invoices", "invoice_lines", "counts",
          "markdown_labels", "workflow_policies")


def upgrade() -> None:
    run(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    run("".join(f"DROP TRIGGER IF EXISTS {t}_audit ON {t};\n" for t in TABLES) +
        "DROP FUNCTION IF EXISTS audit_row_change();\nDROP INDEX IF EXISTS audit_events_by_entity;\nDROP INDEX IF EXISTS audit_events_by_actor;\n")
