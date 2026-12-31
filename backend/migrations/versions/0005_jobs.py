"""background jobs: retry, dead-letter, deduplication

Revision ID: 0005
Revises: 0004
"""
from pathlib import Path

from alembic import op


def run(sql: str) -> None:
    """Send SQL straight to the driver: no bind-parameter parsing, so ':' and '%' in the SQL are left alone."""
    op.get_bind().connection.driver_connection.execute(sql)

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parent.parent / "sql" / "0005_jobs.sql"


def upgrade() -> None:
    run(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    run("""
DROP FUNCTION IF EXISTS app_retry_job(bigint);
DROP INDEX IF EXISTS jobs_one_active_per_dedupe;
DROP INDEX IF EXISTS jobs_by_status;
ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_state_shape, DROP CONSTRAINT IF EXISTS jobs_kind_not_blank,
  DROP COLUMN IF EXISTS max_attempts, DROP COLUMN IF EXISTS retry_count, DROP COLUMN IF EXISTS started_at,
  DROP COLUMN IF EXISTS finished_at, DROP COLUMN IF EXISTS lease, DROP COLUMN IF EXISTS dedupe_key,
  DROP COLUMN IF EXISTS created_by, DROP COLUMN IF EXISTS attempt_log;
""")
