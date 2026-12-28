"""Move a StockPilot V2 store (SQLite file) into an existing, empty V3 store and prove it reconciles.

    python scripts/migrate_v2.py V2.sqlite3 --tenant <uuid> --store <uuid> --user <uuid> [--storage-dir DIR]

Needs DATABASE_URL (the stockpilot_app role). The store must already exist (sign up, then create the store) and
be empty; `--user` must be an owner of the tenant. Prints the reconciliation; exits non-zero and changes nothing
if anything differs.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.domain.permissions import Role   # noqa: E402
from app.persistence.db import connect, tenant_tx   # noqa: E402
from app.persistence.storage import LocalDirectoryStorage   # noqa: E402
from app.persistence.v2_migration import MigrationContext, MigrationError, migrate_v2   # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("v2_file")
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--store", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--storage-dir", help="keep a copy of the V2 file here (under the tenant's prefix)")
    args = ap.parse_args(argv)
    with connect(os.environ["DATABASE_URL"]) as conn:
        with tenant_tx(conn, args.tenant, args.user):
            role = conn.execute("SELECT role FROM memberships WHERE user_id = %s", (args.user,)).fetchone()
        if role is None:
            print("that user does not belong to the tenant", file=sys.stderr)
            return 2
        storage = LocalDirectoryStorage(args.storage_dir) if args.storage_dir else None
        try:
            result = migrate_v2(conn, MigrationContext(args.tenant, args.store, args.user, Role(role["role"])), args.v2_file, storage)
        except (MigrationError, PermissionError) as exc:
            print(f"NOT MIGRATED (nothing was changed): {exc}", file=sys.stderr)
            return 1
    print(json.dumps({"batch_id": result.batch_id, "already_migrated": result.replayed, **result.summary}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
