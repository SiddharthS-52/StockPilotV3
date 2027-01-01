"""readiness: the application roles may read the schema version

Revision ID: 0006
Revises: 0005
"""
from pathlib import Path

from alembic import op


def run(sql: str) -> None:
    """Send SQL straight to the driver: no bind-parameter parsing, so ':' and '%' in the SQL are left alone."""
    op.get_bind().connection.driver_connection.execute(sql)


revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parent.parent / "sql" / "0006_schema_version.sql"


def upgrade() -> None:
    run(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    run("REVOKE SELECT ON alembic_version FROM stockpilot_app, stockpilot_worker;")
