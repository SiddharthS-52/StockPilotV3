"""team invitations and the member directory

Revision ID: 0004
Revises: 0003
"""
from pathlib import Path

from alembic import op


def run(sql: str) -> None:
    """Send SQL straight to the driver: no bind-parameter parsing, so ':' and '%' in the SQL are left alone."""
    op.get_bind().connection.driver_connection.execute(sql)

revision = "0004"
down_revision = '0003'
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parent.parent / "sql" / "0004_invitations.sql"


def upgrade() -> None:
    run(SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    run("""
DROP POLICY IF EXISTS users_visible ON users;
CREATE POLICY users_self ON users FOR SELECT USING (id = current_app_user());
DROP TABLE IF EXISTS invitation_stores, invitations CASCADE;
""")
