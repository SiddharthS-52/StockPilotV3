"""jobs remember the request that queued them

Revision ID: 0007
Revises: 0006
"""
from pathlib import Path

from alembic import op


def run(sql: str) -> None:
    """Send SQL straight to the driver: no bind-parameter parsing, so ':' and '%' in the SQL are left alone."""
    op.get_bind().connection.driver_connection.execute(sql)


revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parent.parent / "sql" / "0007_job_request_id.sql"


def upgrade() -> None:
    run(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    run("ALTER TABLE jobs DROP COLUMN IF EXISTS request_id;")
