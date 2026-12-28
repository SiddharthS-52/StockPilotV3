"""catalogue and append-only ledger

Revision ID: 0002
Revises: 0001
"""
from pathlib import Path

from alembic import op


def run(sql: str) -> None:
    """Send SQL straight to the driver: no bind-parameter parsing, so ':' and '%' in the SQL are left alone."""
    op.get_bind().connection.driver_connection.execute(sql)

revision = "0002"
down_revision = '0001'
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parent.parent / "sql" / "0002_catalog_and_ledger.sql"


def upgrade() -> None:
    run(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    run("""
DROP TABLE IF EXISTS value_events, lot_events, inventory_lots, sales_complete_days, counts, ledger_entries,
  import_batches, policies, supplier_items, suppliers, products CASCADE;
""")
