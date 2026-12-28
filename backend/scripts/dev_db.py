"""Create the three roles and a database, then run the migrations (local development).

    python scripts/dev_db.py                      # uses DEV_DB_ADMIN_URL, database name 'stockpilot'

Passwords are local-only defaults; production passwords come from the platform's secret store.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.persistence import migrate, provision   # noqa: E402

DEV_PASSWORDS = {provision.OWNER: "owner-dev-pw", provision.APP: "app-dev-pw", provision.WORKER: "worker-dev-pw"}


def setup(admin_url: str, database: str = "stockpilot", passwords: dict | None = None) -> dict[str, str]:
    """Idempotent: roles are re-synced, the database is created if missing, migrations are applied."""
    passwords = passwords or DEV_PASSWORDS
    with psycopg.connect(admin_url, autocommit=True) as admin:
        provision.provision_roles(admin, passwords)
        if not admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,)).fetchone():
            provision.create_database(admin, database)
    urls = {role: provision.role_conninfo(admin_url, role, passwords[role], database) for role in provision.ROLES}
    migrate.upgrade(urls[provision.OWNER])
    return urls


if __name__ == "__main__":
    urls = setup(os.environ["DEV_DB_ADMIN_URL"])
    print("Database ready. Set DATABASE_URL / DATABASE_WORKER_URL / DATABASE_OWNER_URL as in backend/.env.example.")
