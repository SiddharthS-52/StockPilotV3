"""Bring the database schema up to date (a deploy step) or check whether it is.

    python scripts/migrate_db.py            # apply pending migrations as the schema owner (DATABASE_OWNER_URL)
    python scripts/migrate_db.py --check    # change nothing; exit 1 if the database is behind (or ahead of) this code

DATABASE_OWNER_URL is a normal PostgreSQL connection string for the stockpilot_owner role.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.persistence import migrate   # noqa: E402


def current_revision(url: str) -> str | None:
    with psycopg.connect(url) as conn:
        if not conn.execute("SELECT to_regclass('public.alembic_version')").fetchone()[0]:
            return None
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        return row[0] if row else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    url = os.environ.get("DATABASE_OWNER_URL")
    if not url:
        print("set DATABASE_OWNER_URL", file=sys.stderr)
        return 2
    head = migrate.head_revision()
    before = current_revision(url)
    if args.check:
        print(f"database: {before or 'empty'}; this code expects: {head}")
        return 0 if before == head else 1
    if before == head:
        print(f"already at {head}; nothing to do")
        return 0
    migrate.upgrade(url)
    after = current_revision(url)
    print(f"migrated {before or 'empty'} -> {after}")
    return 0 if after == head else 1


if __name__ == "__main__":
    sys.exit(main())
