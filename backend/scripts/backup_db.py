"""Back up the database, and prove the backups can be restored.

    python scripts/backup_db.py backup  --out backups/2027-01-01.dump     # BACKUP_DATABASE_URL (the stockpilot_backup role)
    python scripts/backup_db.py verify  backups/2027-01-01.dump           # file matches its manifest and is readable
    python scripts/backup_db.py restore backups/2027-01-01.dump --as stockpilot_restored   # RESTORE_ADMIN_URL (a superuser)
    python scripts/backup_db.py drill   --workdir backups [--storage-dir DIR] [--keep]      # backup + restore + reconcile + clean up

`drill` is the scheduled proof: exit status 0 only if the restored scratch database reconciles with the backup and works.
Needs the PostgreSQL client tools (pg_dump, pg_restore; PG_BIN_DIR if not on PATH), at least as new as the server.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.persistence import backup   # noqa: E402
from app.persistence.storage import LocalDirectoryStorage   # noqa: E402


def _need(name: str) -> str:
    if not os.environ.get(name):
        raise SystemExit(f"set {name}")
    return os.environ[name]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup"); b.add_argument("--out", required=True)
    v = sub.add_parser("verify"); v.add_argument("dump")
    r = sub.add_parser("restore"); r.add_argument("dump"); r.add_argument("--as", dest="name", required=True)
    d = sub.add_parser("drill"); d.add_argument("--workdir", required=True); d.add_argument("--storage-dir"); d.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.command == "backup":
            manifest = backup.create_backup(_need("BACKUP_DATABASE_URL"), args.out)
            print(json.dumps({"dump": args.out, "bytes": manifest["dump_bytes"], "sha256": manifest["dump_sha256"], "tables": len(manifest["tables"]),
                              "rows": sum(t["rows"] for t in manifest["tables"].values()), "created_at": manifest["created_at"]}, indent=1))
        elif args.command == "verify":
            backup.verify_backup(args.dump, backup.read_manifest(args.dump))
            print("ok: the file matches its manifest and is a readable backup")
        elif args.command == "restore":
            backup.restore_backup(args.dump, _need("RESTORE_ADMIN_URL"), args.name)
            print(f"restored into database {args.name!r}; run `drill` or reconcile before pointing anything at it")
        else:
            storage = LocalDirectoryStorage(args.storage_dir) if args.storage_dir else None
            report = backup.run_drill(_need("BACKUP_DATABASE_URL"), _need("RESTORE_ADMIN_URL"), args.workdir, storage=storage, keep=args.keep,
                                      on_step=lambda step: print(f"... {step}", file=sys.stderr, flush=True))
            print(json.dumps(asdict(report), indent=1))
            return 0 if report.ok else 1
    except (backup.BackupError, backup.RestoreError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
