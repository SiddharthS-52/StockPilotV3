"""Logical backups and a restore that proves itself (plan step 2.8).

A backup is a `pg_dump` custom-format file plus a manifest taken from THE SAME database snapshot: per-table row
counts and content checksums, and a fingerprint of the structure (columns, constraints, indexes, row-level
security, policies, triggers, functions, privileges). `restore_backup` loads the file into a brand-new database;
`reconcile` then compares the restored database with the manifest; `smoke_checks` proves the restored database
still WORKS the way production does (tenant isolation as the app role, append-only history, id sequences ahead of
the data). `run_drill` does all of it end to end and throws the scratch database away.

Why a special role: row-level security is forced on every tenant table, so only a role that bypasses it
(`provision.BACKUP`) can dump everything; pg_dump refuses to produce a silently incomplete dump for anyone else.

The provider's own backups (point-in-time recovery) are the first line. This dump is the second: portable
between providers (decision D1) and independent of any one of them. It contains personal data: store it encrypted.
Passwords never appear on a command line or in a manifest.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import psycopg
from psycopg import sql
from psycopg.rows import dict_row, tuple_row
from psycopg.conninfo import conninfo_to_dict

from . import provision
from .storage import ObjectStorage

FORMAT = "stockpilot-backup/1"


class BackupError(Exception):
    pass


class RestoreError(Exception):
    pass


# ---------------------------------------------------------------- finding and running the PostgreSQL tools

def find_tool(name: str, bin_dir: str | os.PathLike | None = None) -> str:
    """`pg_dump`/`pg_restore`: from `bin_dir`, else $PG_BIN_DIR, else PATH."""
    directory = bin_dir or os.environ.get("PG_BIN_DIR")
    if directory:
        for candidate in (Path(directory) / name, Path(directory) / f"{name}.exe"):
            if candidate.is_file():
                return str(candidate)
        raise BackupError(f"{name} not found in {directory}")
    found = shutil.which(name)
    if not found:
        raise BackupError(f"{name} not found: install the PostgreSQL client tools (version of the server or newer), or set PG_BIN_DIR")
    return found


def parse_major(version_output: str) -> int | None:
    """`pg_dump (PostgreSQL) 16.15`, `pg_dump (PostgreSQL) 16.13 (Ubuntu 16.13-1.pgdg24.04+1)`, `... 18beta1` -> the major number."""
    import re
    found = re.search(r"\(PostgreSQL\)\s+(\d+)", version_output)
    return int(found.group(1)) if found else None


def tool_major(path: str) -> int:
    """Major version of a PostgreSQL client tool."""
    major = parse_major(subprocess.run([path, "--version"], capture_output=True, text=True).stdout)
    if major is None:
        raise BackupError(f"cannot tell the version of {path}")
    return major


def _libpq(conninfo: str, dbname: str | None = None) -> tuple[list[str], dict]:
    """Connection flags for the command-line tools; the password travels in the environment, never in argv."""
    parts = conninfo_to_dict(conninfo)
    args = []
    for flag, key in (("--host", "host"), ("--port", "port"), ("--username", "user")):
        if parts.get(key):
            args.append(f"{flag}={parts[key]}")
    args.append(f"--dbname={dbname or parts.get('dbname') or 'postgres'}")
    env = {**os.environ}
    if parts.get("password"):
        env["PGPASSWORD"] = parts["password"]
    return args, env


def _run(argv: list[str], env: dict, error: type[Exception]) -> str:
    done = subprocess.run(argv, env=env, capture_output=True, text=True)
    if done.returncode != 0:
        raise error(f"{Path(argv[0]).stem} failed (exit {done.returncode}): {done.stderr.strip()[-1500:]}")
    return done.stdout


def _tuples(conn, query, params=()) -> list[tuple]:
    with conn.cursor(row_factory=tuple_row) as cur:
        return cur.execute(query, params).fetchall()


def _dicts(conn, query, params=()) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(query, params).fetchall()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


# ---------------------------------------------------------------- what a database looks like

STRUCTURE_QUERIES = {
    "columns": "SELECT table_name || '.' || column_name || ' ' || data_type || ' null=' || is_nullable || ' default=' || COALESCE(column_default, '') || "
               "' identity=' || is_identity || ' ' || COALESCE(identity_generation, '') AS line FROM information_schema.columns WHERE table_schema = 'public'",
    "constraints": "SELECT conrelid::regclass::text || ' ' || conname || ' ' || pg_get_constraintdef(oid) AS line FROM pg_constraint WHERE connamespace = 'public'::regnamespace",
    "indexes": "SELECT indexdef AS line FROM pg_indexes WHERE schemaname = 'public'",
    "security": "SELECT relname || ' rls=' || relrowsecurity || ' forced=' || relforcerowsecurity AS line FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'",
    "policies": "SELECT tablename || ' ' || policyname || ' ' || permissive || ' ' || roles::text || ' ' || cmd || ' ' || COALESCE(qual, '') || ' ' || COALESCE(with_check, '') AS line "
                "FROM pg_policies WHERE schemaname = 'public'",
    "triggers": "SELECT tgrelid::regclass::text || ' ' || pg_get_triggerdef(oid) AS line FROM pg_trigger WHERE NOT tgisinternal",
    "functions": "SELECT oid::regprocedure::text || ' definer=' || prosecdef || ' config=' || COALESCE(proconfig::text, '') || ' src=' || md5(prosrc) || ' acl=' || COALESCE(proacl::text, '') AS line "
                 "FROM pg_proc WHERE pronamespace = 'public'::regnamespace",
    "privileges": "SELECT relname || ' ' || relkind::text || ' acl=' || COALESCE(relacl::text, '') AS line FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'S', 'v')",
    "extensions": "SELECT extname AS line FROM pg_extension",
}


def fingerprint(conn: psycopg.Connection) -> dict:
    """Row counts, order-independent content checksums and the structure of the `public` schema.

    `conn` must bypass row-level security (the backup role or a superuser); the caller owns the transaction, so this
    can run inside an exported snapshot. Times are read in UTC so the text of a row is the same everywhere.
    """
    conn.execute("SET TIME ZONE 'UTC'")
    conn.execute("SET extra_float_digits = 1")
    tables = {}
    for (name,) in _tuples(conn, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"):
        rows, checksum = _tuples(conn, sql.SQL("SELECT count(*), COALESCE(sum((('x' || substr(md5(t::text), 1, 15))::bit(60))::bigint), 0)::text "
                                              "FROM public.{} t").format(sql.Identifier(name)))[0]
        tables[name] = {"rows": rows, "checksum": checksum}
    structure = {category: sorted(str(r[0]) for r in _tuples(conn, query)) for category, query in STRUCTURE_QUERIES.items()}
    version = _tuples(conn, "SELECT version_num FROM alembic_version") if "alembic_version" in tables else []
    return {"tables": tables, "structure": structure, "schema_version": version[0][0] if version else None}


# ---------------------------------------------------------------- backup

def create_backup(source_conninfo: str, dump_path: str | os.PathLike, *, bin_dir=None) -> dict:
    """Dump the database to `dump_path` and write `<dump>.manifest.json` beside it. Returns the manifest.

    The dump and the manifest come from one exported snapshot, so they agree even while the application is writing.
    `source_conninfo` must be the backup role (see `provision.provision_backup_role`).
    """
    dump = Path(dump_path)
    dump.parent.mkdir(parents=True, exist_ok=True)
    pg_dump = find_tool("pg_dump", bin_dir)
    pg_restore = find_tool("pg_restore", bin_dir)
    partial = dump.with_name(dump.name + ".partial")
    args, env = _libpq(source_conninfo)
    try:
        with psycopg.connect(source_conninfo, autocommit=False) as conn:
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            conn.read_only = True
            snapshot = _tuples(conn, "SELECT pg_export_snapshot()")[0][0]
            created_at = _tuples(conn, "SELECT now()::text")[0][0]
            server_version = conn.info.server_version
            client = tool_major(pg_dump)
            if client > server_version // 10000:
                raise BackupError(f"pg_dump {client} is newer than the server ({server_version // 10000}): its dump would not restore on a server of the "
                                  f"same version. Use the client tools of the server's major version (PG_BIN_DIR).")
            _run([pg_dump, "--format=custom", "--no-password", f"--snapshot={snapshot}", f"--file={partial}", *args], env, BackupError)
            manifest_body = fingerprint(conn)
        _run([pg_restore, "--list", str(partial)], env, BackupError)                 # the file must be readable as a backup
        version_text = _run([pg_dump, "--version"], env, BackupError).strip()
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    partial.replace(dump)
    manifest = {"format": FORMAT, "created_at": created_at, "server_version": server_version, "pg_dump": version_text,
                "dump_file": dump.name, "dump_bytes": dump.stat().st_size, "dump_sha256": _sha256(dump), **manifest_body}
    manifest_path(dump).write_text(json.dumps(manifest, indent=1, sort_keys=True), encoding="utf-8")
    return manifest


def manifest_path(dump: str | os.PathLike) -> Path:
    dump = Path(dump)
    return dump.with_name(dump.name + ".manifest.json")


def read_manifest(dump: str | os.PathLike) -> dict:
    try:
        manifest = json.loads(manifest_path(dump).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"cannot read the manifest of {dump}: {exc}") from None
    if manifest.get("format") != FORMAT:
        raise BackupError(f"unknown backup format {manifest.get('format')!r}")
    return manifest


def verify_backup(dump: str | os.PathLike, manifest: dict, *, bin_dir=None) -> None:
    """The file is the one the manifest describes (size and SHA-256) and is a readable archive."""
    path = Path(dump)
    if not path.is_file():
        raise BackupError(f"{path} does not exist")
    if path.stat().st_size != manifest["dump_bytes"] or _sha256(path) != manifest["dump_sha256"]:
        raise BackupError("the backup file does not match its manifest (damaged or replaced)")
    _run([find_tool("pg_restore", bin_dir), "--list", str(path)], {**os.environ}, BackupError)


# ---------------------------------------------------------------- restore and proof

def restore_backup(dump: str | os.PathLike, admin_conninfo: str, dbname: str, *, manifest: dict | None = None, bin_dir=None) -> str:
    """Restore into a NEW database `dbname` (never over an existing one). `admin_conninfo`: a superuser. Returns its conninfo.

    The three application roles must already exist on the server (`provision.provision_roles`): the dump refers to them.
    A failed restore drops the half-built database.
    """
    path = Path(dump)
    manifest = manifest or read_manifest(path)
    verify_backup(path, manifest, bin_dir=bin_dir)
    pg_restore = find_tool("pg_restore", bin_dir)
    with psycopg.connect(admin_conninfo, autocommit=True) as admin:
        missing = [r for r in provision.ROLES if not admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (r,)).fetchone()]
        if missing:
            raise RestoreError(f"create the roles first (provision_roles): missing {', '.join(missing)}")
        if admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone():
            raise RestoreError(f"database {dbname!r} already exists; restore into a new, empty one")
        provision.create_database(admin, dbname)
    args, env = _libpq(admin_conninfo, dbname)
    try:
        _run([pg_restore, "--exit-on-error", "--no-password", *args, str(path)], env, RestoreError)
    except RestoreError:
        with psycopg.connect(admin_conninfo, autocommit=True) as admin:
            provision.drop_database(admin, dbname)
        raise
    return psycopg.conninfo.make_conninfo(admin_conninfo, dbname=dbname)


def _diff(label: str, want: list[str], got: list[str], limit: int = 3) -> list[str]:
    missing, extra = sorted(set(want) - set(got)), sorted(set(got) - set(want))
    out = [f"{label}: missing after restore: {line}" for line in missing[:limit]] + [f"{label}: unexpected after restore: {line}" for line in extra[:limit]]
    if len(missing) > limit or len(extra) > limit:
        out.append(f"{label}: {len(missing)} missing, {len(extra)} unexpected in all")
    return out


def reconcile(manifest: dict, conn: psycopg.Connection) -> list[str]:
    """Differences between the database behind `conn` (superuser or backup role) and the backup's manifest. Empty = identical."""
    actual = fingerprint(conn)
    problems: list[str] = []
    if actual["schema_version"] != manifest["schema_version"]:
        problems.append(f"schema version: backup {manifest['schema_version']}, restored {actual['schema_version']}")
    for name in sorted(set(manifest["tables"]) ^ set(actual["tables"])):
        problems.append(f"table {name}: {'missing after restore' if name in manifest['tables'] else 'not in the backup'}")
    for name, want in sorted(manifest["tables"].items()):
        got = actual["tables"].get(name)
        if got is None:
            continue
        if got["rows"] != want["rows"]:
            problems.append(f"table {name}: {want['rows']} rows in the backup, {got['rows']} restored")
        elif got["checksum"] != want["checksum"]:
            problems.append(f"table {name}: same row count ({want['rows']}) but different content")
    for category in STRUCTURE_QUERIES:
        problems += _diff(category, manifest["structure"][category], actual["structure"][category])
    return problems


def smoke_checks(conn: psycopg.Connection) -> list[str]:
    """Does the restored database WORK like production? `conn`: a superuser connection to it (autocommit).

    * as the app role, a tenant sees exactly its own rows (row-level security survived the restore);
    * history is still append-only;
    * every id sequence is ahead of the data, so the next insert cannot collide.
    """
    problems: list[str] = []
    tenants = [r["id"] for r in _dicts(conn, "SELECT id FROM tenants ORDER BY id")]
    for tenant in tenants[:3]:
        expected = _dicts(conn, "SELECT count(*) AS n FROM ledger_entries WHERE tenant_id = %s", (tenant,))[0]["n"]
        total = _dicts(conn, "SELECT count(*) AS n FROM ledger_entries")[0]["n"]
        with conn.transaction():
            conn.execute("SET LOCAL ROLE stockpilot_app")
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant),))
            seen = _dicts(conn, "SELECT count(*) AS n, count(DISTINCT tenant_id) AS t FROM ledger_entries")[0]
            conn.execute("SELECT set_config('app.tenant_id', '', true)")
            nothing = _dicts(conn, "SELECT count(*) AS n FROM ledger_entries")[0]["n"]
        if seen["n"] != expected or seen["t"] > 1:
            problems.append(f"row-level security: the app role sees {seen['n']} ledger rows of tenant {tenant}, expected {expected}")
        if nothing != 0 and total:
            problems.append("row-level security: the app role sees rows without a tenant context")
    if _dicts(conn, "SELECT 1 FROM ledger_entries LIMIT 1"):
        try:
            with conn.transaction():
                conn.execute("UPDATE ledger_entries SET note = note WHERE id = (SELECT min(id) FROM ledger_entries)")
            problems.append("history is no longer append-only: an UPDATE of a ledger entry succeeded")
        except psycopg.errors.IntegrityConstraintViolation:
            pass
    for row in _dicts(conn, "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public' AND is_identity = 'YES'"):
        table, column = row["table_name"], row["column_name"]
        highest = _dicts(conn, sql.SQL("SELECT max({}) AS m FROM public.{}").format(sql.Identifier(column), sql.Identifier(table)))[0]["m"]
        seq = _dicts(conn, "SELECT pg_get_serial_sequence(%s, %s) AS s", (f"public.{table}", column))[0]["s"]
        state = _dicts(conn, sql.SQL("SELECT last_value, is_called FROM {}").format(sql.SQL(seq)))[0]
        if highest is not None and (not state["is_called"] or state["last_value"] < highest):
            problems.append(f"sequence of {table}.{column} is behind the data (last value {state['last_value']}, highest id {highest})")
    return problems


def missing_files(conn: psycopg.Connection, storage: ObjectStorage) -> list[str]:
    """Uploaded originals the database refers to that storage does not hold (the database and the blobs are backed up separately)."""
    refs = _dicts(conn, "SELECT tenant_id, file_key, 'import ' || id::text AS what FROM import_batches WHERE file_key IS NOT NULL "
                        "UNION ALL SELECT tenant_id, file_key, 'invoice ' || invoice_id FROM invoices WHERE file_key IS NOT NULL")
    return [f"{r['what']}: {r['file_key']} (tenant {r['tenant_id']})" for r in refs if not storage.exists(r["tenant_id"], r["file_key"])]


# ---------------------------------------------------------------- the drill

@dataclass
class DrillReport:
    ok: bool
    problems: list[str] = field(default_factory=list)
    dump: str = ""
    dump_bytes: int = 0
    tables: int = 0
    rows: int = 0
    seconds: dict = field(default_factory=dict)
    restored_database: str | None = None        # only when kept


def run_drill(source_conninfo: str, admin_conninfo: str, workdir: str | os.PathLike, *, bin_dir=None, storage: ObjectStorage | None = None,
              keep: bool = False, on_step: Callable[[str], None] = lambda s: None) -> DrillReport:
    """Back up, restore into a scratch database, prove the restore, and drop the scratch database (unless `keep`)."""
    report, clock = DrillReport(ok=False), time.monotonic()
    stamp = lambda step: report.seconds.__setitem__(step, round(time.monotonic() - clock, 3))
    dump = Path(workdir) / f"stockpilot-{uuid.uuid4().hex[:8]}.dump"
    scratch = f"drill_{uuid.uuid4().hex[:10]}"
    created = False
    try:
        on_step("backup")
        manifest = create_backup(source_conninfo, dump, bin_dir=bin_dir)
        stamp("backup")
        report.dump, report.dump_bytes = str(dump), manifest["dump_bytes"]
        report.tables, report.rows = len(manifest["tables"]), sum(t["rows"] for t in manifest["tables"].values())
        on_step("restore")
        restored = restore_backup(dump, admin_conninfo, scratch, manifest=manifest, bin_dir=bin_dir)
        created = True
        stamp("restore")
        on_step("reconcile")
        with psycopg.connect(restored, autocommit=True) as conn:
            report.problems += reconcile(manifest, conn)
            stamp("reconcile")
            report.problems += smoke_checks(conn)
            if storage is not None:
                report.problems += [f"missing file: {m}" for m in missing_files(conn, storage)]
            stamp("checks")
    except (BackupError, RestoreError, psycopg.Error) as exc:
        report.problems.append(f"{type(exc).__name__}: {exc}")
    finally:
        if created and not keep:
            with psycopg.connect(admin_conninfo, autocommit=True) as admin:
                provision.drop_database(admin, scratch)
    report.ok = not report.problems
    report.restored_database = scratch if created and keep else None
    return report
