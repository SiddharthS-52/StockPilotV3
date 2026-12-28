"""purchase orders, invoices, records held for review

Revision ID: 0003
Revises: 0002
"""
from pathlib import Path

from alembic import op


def run(sql: str) -> None:
    """Send SQL straight to the driver: no bind-parameter parsing, so ':' and '%' in the SQL are left alone."""
    op.get_bind().connection.driver_connection.execute(sql)

revision = "0003"
down_revision = '0002'
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parent.parent / "sql" / "0003_orders_invoices_records.sql"


def upgrade() -> None:
    run(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    run("""
DROP TABLE IF EXISTS markdown_labels, quarantine_items, invoice_lines, invoices, purchase_order_lines, purchase_orders CASCADE;
""")
