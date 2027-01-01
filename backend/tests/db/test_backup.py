"""Step 2.8: backups, and a restore that is proven by reconciliation (not by hope).

Acceptance: a backup restored into a clean database reconciles with the source, and the restored database works:
the V3 engine's analysis of the restored rows equals V2's own analysis of the store they came from.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import psycopg
import pytest

from app.domain import engine
from app.domain.permissions import Role
from app.persistence import backup, migrate, provision
from app.persistence.backup import BackupError, RestoreError, create_backup, find_tool, fingerprint, missing_files, read_manifest, reconcile
from app.persistence.backup import restore_backup, run_drill, smoke_checks, verify_backup
from app.persistence.db import connect, tenant_tx
from app.persistence.engine_loader import load_engine_store
from app.persistence.import_pipeline import SALES, ImportContext, run_import
from app.persistence.jobs import enqueue, run_batch
from app.persistence.storage import LocalDirectoryStorage
from tests.db.conftest import PASSWORDS
from tests.db.test_v2_migration import Org, assert_same_report, canonical
from tests.support.legacy import legacy_logic, legacy_store
from tests.support.neutral import neutralize_report
from tests.support.scenarios import worked_store

BACKUP_PASSWORD = "backup-test-pw"
NOW = lambda: datetime(2026, 10, 28, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="session")
def pg_bin(server_url):
    """PostgreSQL client tools of the SAME major version as the server (a newer pg_dump writes SQL an older server cannot restore):
    $PG_BIN_DIR, else the one on PATH if it matches, else the ones bundled with the embedded test server."""
    with psycopg.connect(server_url) as c:
        major = c.info.server_version // 10000
    if os.environ.get("PG_BIN_DIR"):
        return os.environ["PG_BIN_DIR"]
    on_path = shutil.which("pg_dump")
    if on_path and backup.tool_major(on_path) == major:
        return str(Path(on_path).parent)
    try:
        from pixeltable_pgserver import utils
    except ImportError:
        pytest.skip(f"no pg_dump {major} found (set PG_BIN_DIR)")
    found = utils.POSTGRES_VERSIONS.get(major)
    if not found or not any((found / n).exists() for n in ("pg_dump", "pg_dump.exe")):
        pytest.skip(f"no pg_dump {major} found")
    return str(found)


class Source:
    """A migrated database with real content: a V2 worked store, imports, jobs and stored originals."""

    def __init__(self, server_url, root: Path, v2_db: Path):
        self.server_url, self.root = server_url, root
        self.name = "src_" + uuid.uuid4().hex[:8]
        with psycopg.connect(server_url, autocommit=True) as admin:
            provision.provision_roles(admin, PASSWORDS)
            provision.provision_backup_role(admin, BACKUP_PASSWORD)
            provision.create_database(admin, self.name)
        self.urls = {role: provision.role_conninfo(server_url, role, PASSWORDS[role], self.name) for role in provision.ROLES}
        self.urls["admin"] = psycopg.conninfo.make_conninfo(server_url, dbname=self.name)
        self.urls[provision.BACKUP] = provision.role_conninfo(server_url, provision.BACKUP, BACKUP_PASSWORD, self.name)
        migrate.upgrade(self.urls[provision.OWNER])
        self.storage = LocalDirectoryStorage(root / "blobs")
        self.org = Org(self.urls)
        self.org.migrate(v2_db, self.storage)
        with psycopg.connect(self.urls["admin"]) as c:                                   # a product with plenty of stock
            self.sku = c.execute("SELECT sku FROM ledger_entries WHERE store_id = %s AND affects_stock GROUP BY sku ORDER BY sum(quantity_delta) DESC, sku LIMIT 1", (self.org.store,)).fetchone()[0]
        ctx = ImportContext(self.org.tenant, self.org.store, self.org.user, Role.OWNER)
        first = run_import(self.org.conn, ctx, self.storage, kind=SALES, filename="x.csv", now_fn=NOW,
                           data=f"date,sku,units_sold,unit_price\n2026-10-26,{self.sku},1,5.00\n".encode())
        assert first.status == "posted", first.summary.get("errors")
        enqueue(self.org.conn, self.org.tenant, "t.backup", {"n": 1}, user_id=self.org.user)
        self.other = Org(self.urls)                                                      # a second tenant, so isolation has something to protect
        with tenant_tx(self.other.conn, self.other.tenant, self.other.user):
            self.other.conn.execute("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price) VALUES (%s,%s,'OTHER-1','x','Dry',5)", (self.other.tenant, self.other.store))
            self.other.conn.execute("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type) VALUES (%s,%s,'OTHER-1','2026-10-22','opening',7,'opening')",
                                    (self.other.tenant, self.other.store))

    def drop(self):
        self.org.conn.close()
        self.other.conn.close()
        with psycopg.connect(self.server_url, autocommit=True) as admin:
            provision.drop_database(admin, self.name)


@pytest.fixture(scope="module")
def v2(tmp_path_factory):
    path = tmp_path_factory.mktemp("v2") / "v2.sqlite3"
    last = worked_store(path, seed=1)
    return path, last


@pytest.fixture(scope="module")
def source(server_url, pg_bin, tmp_path_factory, v2):
    s = Source(server_url, tmp_path_factory.mktemp("src"), v2[0])
    yield s
    s.drop()


@pytest.fixture
def dump(source, pg_bin, tmp_path):
    path = tmp_path / "backup.dump"
    return path, create_backup(source.urls[provision.BACKUP], path, bin_dir=pg_bin)


def databases(server_url):
    with psycopg.connect(server_url) as c:
        return {r[0] for r in c.execute("SELECT datname FROM pg_database").fetchall()}


def restored(source, dump_path, pg_bin, manifest=None):
    name = "rst_" + uuid.uuid4().hex[:8]
    return name, restore_backup(dump_path, source.urls["admin"], name, manifest=manifest, bin_dir=pg_bin)


def drop(source, name):
    with psycopg.connect(source.server_url, autocommit=True) as admin:
        provision.drop_database(admin, name)


# ---------------------------------------------------------------- the acceptance criterion

def test_the_drill_backs_up_restores_reconciles_and_cleans_up(source, pg_bin, tmp_path):
    before = databases(source.server_url)
    report = run_drill(source.urls[provision.BACKUP], source.urls["admin"], tmp_path, bin_dir=pg_bin, storage=source.storage)
    assert report.ok, report.problems
    assert report.tables >= 25 and report.rows > 10_000 and report.dump_bytes > 0 and set(report.seconds) == {"backup", "restore", "reconcile", "checks"}
    assert Path(report.dump).is_file() and databases(source.server_url) == before              # the scratch database is gone


def test_the_restored_database_reproduces_v2s_whole_analysis(source, v2, dump, pg_bin):
    """The end-to-end proof: V2 store -> migration -> PostgreSQL -> backup -> restore -> engine == V2's own engine."""
    path, manifest = dump
    name, conninfo = restored(source, path, pg_bin, manifest)
    try:
        app_url = provision.role_conninfo(source.server_url, provision.APP, PASSWORDS[provision.APP], name)
        with connect(app_url) as conn:
            store = load_engine_store(conn, source.org.tenant, source.org.store, source.org.user)
        db, last = v2
        old = neutralize_report(legacy_logic.analyze(legacy_store.load(db), last, now_hour=9))
        assert_same_report(canonical(old), canonical(engine.analyze(store, last, now_hour=9)))
        assert len(store["products"]) == 50
    finally:
        drop(source, name)


def test_the_restored_database_takes_new_work_as_production_does(source, dump, pg_bin):
    path, manifest = dump
    name, conninfo = restored(source, path, pg_bin, manifest)
    try:
        app_url = provision.role_conninfo(source.server_url, provision.APP, PASSWORDS[provision.APP], name)
        worker_url = provision.role_conninfo(source.server_url, provision.WORKER, PASSWORDS[provision.WORKER], name)
        ctx = ImportContext(source.org.tenant, source.org.store, source.org.user, Role.OWNER)
        with connect(app_url) as conn:
            out = run_import(conn, ctx, source.storage, kind=SALES, filename="again.csv", now_fn=NOW,
                             data=f"date,sku,units_sold,unit_price\n2026-10-27,{source.sku},1,5.00\n".encode())
            assert out.status == "posted", out.summary
            assert out.summary["created"] == 1                                                   # new ids do not collide with restored ones
            job = enqueue(conn, source.org.tenant, "t.after", {}, user_id=source.org.user)
        with connect(worker_url) as conn:
            assert run_batch(conn, {"t.after": lambda c, x: {"ok": 1}}, backoff_base_seconds=0, backoff_cap_seconds=0).done == 1
        assert job.created
    finally:
        drop(source, name)


# ---------------------------------------------------------------- the manifest and the file

def test_the_manifest_describes_every_table_and_the_structure_and_holds_no_secret(source, dump):
    path, manifest = dump
    assert manifest == read_manifest(path) and manifest["format"] == "stockpilot-backup/1" and manifest["schema_version"] == "0009"
    assert {"ledger_entries", "jobs", "import_batches", "alembic_version"} <= set(manifest["tables"])
    assert manifest["tables"]["ledger_entries"]["rows"] > 10_000 and manifest["dump_sha256"] and manifest["server_version"] >= 160000
    assert set(manifest["structure"]) == set(backup.STRUCTURE_QUERIES) and all(manifest["structure"][k] for k in ("columns", "constraints", "policies", "triggers", "functions"))
    text = Path(str(path) + ".manifest.json").read_text(encoding="utf-8")
    for secret in (BACKUP_PASSWORD, *PASSWORDS.values()):
        assert secret not in text


def test_passwords_travel_in_the_environment_never_on_the_command_line():
    args, env = backup._libpq("host=db.example port=5433 user=u password=s3cret dbname=app")
    assert "s3cret" not in " ".join(args) and env["PGPASSWORD"] == "s3cret" and "--dbname=app" in args and "--host=db.example" in args


def test_a_damaged_or_replaced_file_is_refused_before_anything_is_restored(source, dump, pg_bin, tmp_path):
    path, manifest = dump
    before = databases(source.server_url)
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    bad = tmp_path / "bad.dump"
    bad.write_bytes(bytes(data))
    bad.with_name(bad.name + ".manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(BackupError, match="does not match its manifest"):
        restore_backup(bad, source.urls["admin"], "never_" + uuid.uuid4().hex[:6], manifest=manifest, bin_dir=pg_bin)
    with pytest.raises(BackupError, match="does not exist"):
        restore_backup(tmp_path / "missing.dump", source.urls["admin"], "never_" + uuid.uuid4().hex[:6], manifest=manifest, bin_dir=pg_bin)
    with pytest.raises(BackupError, match="does not match its manifest"):
        verify_backup(bad, manifest, bin_dir=pg_bin)
    assert databases(source.server_url) == before
    verify_backup(path, manifest, bin_dir=pg_bin)


def test_a_backup_taken_without_the_backup_role_is_refused_not_silently_incomplete(source, pg_bin, tmp_path):
    for role in (provision.APP, provision.OWNER):
        with pytest.raises((BackupError, psycopg.Error)):
            create_backup(source.urls[role], tmp_path / f"{role}.dump", bin_dir=pg_bin)
    assert not list(tmp_path.glob("*.dump*"))                                             # no partial file is left behind


def test_the_backup_role_reads_everything_and_writes_nothing(source):
    with connect(source.urls[provision.BACKUP]) as c:
        assert c.execute("SELECT count(*) AS n FROM ledger_entries").fetchone()["n"] > 10_000               # every tenant's rows, despite forced RLS
        assert c.execute("SELECT count(DISTINCT tenant_id) AS n FROM ledger_entries").fetchone()["n"] >= 1
        for statement in ("INSERT INTO audit_events (tenant_id, action, entity_type) VALUES (gen_random_uuid(), 'x', 'x')", "UPDATE jobs SET kind = kind",
                          "DELETE FROM jobs", "CREATE TABLE sneaky (a int)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute(statement)


def test_the_tools_are_found_or_the_error_says_what_to_install(pg_bin, tmp_path, monkeypatch):
    assert Path(find_tool("pg_dump", pg_bin)).exists()
    with pytest.raises(BackupError, match="not found in"):
        find_tool("pg_dump", tmp_path)
    monkeypatch.delenv("PG_BIN_DIR", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(BackupError, match="install the PostgreSQL client tools"):
        find_tool("pg_dump")


# ---------------------------------------------------------------- the restore refuses to do harm

def test_a_restore_never_goes_over_an_existing_database_and_needs_the_roles(source, dump, pg_bin, monkeypatch):
    path, manifest = dump
    with pytest.raises(RestoreError, match="already exists"):
        restore_backup(path, source.urls["admin"], source.name, manifest=manifest, bin_dir=pg_bin)
    monkeypatch.setattr(provision, "ROLES", provision.ROLES + ("stockpilot_nobody",))
    with pytest.raises(RestoreError, match="create the roles first"):
        restore_backup(path, source.urls["admin"], "never_" + uuid.uuid4().hex[:6], manifest=manifest, bin_dir=pg_bin)


# ---------------------------------------------------------------- reconciliation catches what went wrong

@pytest.fixture
def clone(source, dump, pg_bin):
    path, manifest = dump
    name, conninfo = restored(source, path, pg_bin, manifest)
    with psycopg.connect(conninfo, autocommit=True) as conn:
        yield manifest, conn
    drop(source, name)


def test_a_faithful_restore_has_nothing_to_report(clone):
    manifest, conn = clone
    assert reconcile(manifest, conn) == [] and smoke_checks(conn) == []


@pytest.mark.parametrize("damage,expected", [
    ("ALTER TABLE ledger_entries DISABLE TRIGGER ledger_entries_append_only; DELETE FROM ledger_entries WHERE id = (SELECT max(id) FROM ledger_entries)", "table ledger_entries: "),
    ("UPDATE products SET item_name = item_name || '!' WHERE sku = (SELECT min(sku) FROM products)", "different content"),
    ("ALTER TABLE jobs NO FORCE ROW LEVEL SECURITY", "security: "),
    ("DROP POLICY jobs_worker ON jobs", "policies: "),
    ("REVOKE INSERT ON jobs FROM stockpilot_app", "privileges: "),
    ("DROP FUNCTION app_retry_job(bigint)", "functions: "),
    ("CREATE INDEX extra_idx ON products (item_name)", "indexes: "),
    ("ALTER TABLE products ADD COLUMN surprise int", "columns: "),
    ("DROP TRIGGER ledger_entries_append_only ON ledger_entries", "triggers: "),
    ("UPDATE alembic_version SET version_num = '0004'", "schema version"),
    ("CREATE TABLE strays (a int)", "not in the backup"),
    ("DROP TABLE counts CASCADE", "missing after restore"),
])
def test_reconciliation_names_the_difference(clone, damage, expected):
    manifest, conn = clone
    conn.execute(damage)
    problems = reconcile(manifest, conn)
    assert problems and any(expected in p for p in problems), problems
    if expected == "table ledger_entries: ":
        assert any("rows in the backup" in p for p in problems), problems                # a lost row is named as a lost row, not only as changed content


def test_smoke_checks_notice_a_broken_sequence_lost_isolation_and_lost_append_only(clone):
    manifest, conn = clone
    conn.execute("SELECT setval(pg_get_serial_sequence('jobs', 'id'), 1, false)")
    assert any("sequence of jobs.id is behind" in p for p in smoke_checks(conn))
    conn.execute("SELECT setval(pg_get_serial_sequence('jobs', 'id'), (SELECT max(id) FROM jobs))")
    conn.execute("ALTER TABLE ledger_entries NO FORCE ROW LEVEL SECURITY")
    conn.execute("ALTER TABLE ledger_entries DISABLE ROW LEVEL SECURITY")
    assert any("row-level security" in p for p in smoke_checks(conn))
    conn.execute("ALTER TABLE ledger_entries ENABLE ROW LEVEL SECURITY")
    conn.execute("ALTER TABLE ledger_entries FORCE ROW LEVEL SECURITY")
    conn.execute("ALTER TABLE ledger_entries DISABLE TRIGGER ledger_entries_append_only")
    assert any("append-only" in p for p in smoke_checks(conn))


def test_files_the_database_refers_to_must_exist_in_storage(clone, source, tmp_path):
    manifest, conn = clone
    assert missing_files(conn, source.storage) == []
    empty = LocalDirectoryStorage(tmp_path / "empty")
    lost = missing_files(conn, empty)
    assert lost and all("import " in m for m in lost)


def test_the_drill_reports_problems_instead_of_raising_and_still_cleans_up(source, pg_bin, tmp_path):
    before = databases(source.server_url)
    empty = LocalDirectoryStorage(tmp_path / "empty")
    report = run_drill(source.urls[provision.BACKUP], source.urls["admin"], tmp_path, bin_dir=pg_bin, storage=empty)
    assert not report.ok and any(p.startswith("missing file") for p in report.problems) and databases(source.server_url) == before
    broken = run_drill(source.urls[provision.BACKUP], source.urls["admin"], tmp_path, bin_dir=tmp_path / "nowhere")
    assert not broken.ok and "BackupError" in broken.problems[0]


# ---------------------------------------------------------------- a backup is consistent even while the system is busy

def test_a_backup_taken_during_heavy_writes_still_reconciles(source, pg_bin, tmp_path):
    stop, errors = threading.Event(), []

    def writer():
        try:
            with connect(source.urls[provision.APP]) as conn:
                n = 0
                while not stop.is_set():
                    enqueue(conn, source.org.tenant, "t.busy", {"n": n}, user_id=source.org.user)
                    n += 1
        except Exception as exc:                                                              # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        time.sleep(0.5)
        report = run_drill(source.urls[provision.BACKUP], source.urls["admin"], tmp_path, bin_dir=pg_bin)
    finally:
        stop.set()
        thread.join()
    assert not errors and report.ok, report.problems


# ---------------------------------------------------------------- the command line

def test_the_command_line_backs_up_verifies_restores_and_drills(source, pg_bin, tmp_path, monkeypatch, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("backup_script", Path(__file__).resolve().parents[2] / "scripts" / "backup_db.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setenv("PG_BIN_DIR", pg_bin or "")
    if not pg_bin:
        monkeypatch.delenv("PG_BIN_DIR")
    monkeypatch.setenv("BACKUP_DATABASE_URL", source.urls[provision.BACKUP])
    monkeypatch.setenv("RESTORE_ADMIN_URL", source.urls["admin"])
    out = tmp_path / "cli.dump"
    assert script.main(["backup", "--out", str(out)]) == 0 and json.loads(capsys.readouterr().out)["rows"] > 10_000
    assert script.main(["verify", str(out)]) == 0
    name = "cli_" + uuid.uuid4().hex[:6]
    try:
        assert script.main(["restore", str(out), "--as", name]) == 0
        assert script.main(["restore", str(out), "--as", name]) == 1                        # never over an existing database
    finally:
        drop(source, name)
    capsys.readouterr()
    assert script.main(["drill", "--workdir", str(tmp_path), "--storage-dir", str(source.storage.root)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    monkeypatch.delenv("BACKUP_DATABASE_URL")
    with pytest.raises(SystemExit, match="BACKUP_DATABASE_URL"):
        script.main(["backup", "--out", str(tmp_path / "x.dump")])


# ---------------------------------------------------------------- failure paths

def test_a_restore_that_fails_halfway_leaves_no_database_behind(source, dump, pg_bin, monkeypatch):
    path, manifest = dump
    real, name = backup._run, "half_" + uuid.uuid4().hex[:6]

    def failing_after_loading(argv, env, error):
        out = real(argv, env, error)
        if "--exit-on-error" in argv:
            raise error("simulated failure after part of the data was loaded")
        return out

    monkeypatch.setattr(backup, "_run", failing_after_loading)
    with pytest.raises(RestoreError, match="simulated"):
        restore_backup(path, source.urls["admin"], name, manifest=manifest, bin_dir=pg_bin)
    assert name not in databases(source.server_url)


def test_the_drill_runs_the_smoke_checks_and_reports_what_they_find(source, pg_bin, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "smoke_checks", lambda conn: ["the restored database is not usable"])
    report = run_drill(source.urls[provision.BACKUP], source.urls["admin"], tmp_path, bin_dir=pg_bin)
    assert not report.ok and report.problems == ["the restored database is not usable"]


def test_smoke_checks_notice_a_policy_that_shows_one_tenant_the_rows_of_others(clone):
    """Isolation is not only 'no context, no rows': with a tenant chosen, ONLY that tenant's rows may show."""
    manifest, conn = clone
    conn.execute("DROP POLICY tenant_isolation ON ledger_entries")
    conn.execute("CREATE POLICY tenant_isolation ON ledger_entries USING (current_tenant() IS NOT NULL)")
    with conn.cursor() as cur:
        tenants = cur.execute("SELECT count(DISTINCT tenant_id) FROM ledger_entries").fetchone()[0]
    assert tenants >= 2, "the source needs two tenants with ledger rows for this check"
    assert any("the app role sees" in p for p in smoke_checks(conn))


def test_a_pg_dump_newer_than_the_server_is_refused_with_the_reason(source, pg_bin, tmp_path, monkeypatch):
    """CI caught this for real: a newer client's dump (SET transaction_timeout) cannot be restored on the older server."""
    monkeypatch.setattr(backup, "tool_major", lambda path: 99)
    with pytest.raises(BackupError, match="newer than the server"):
        create_backup(source.urls[provision.BACKUP], tmp_path / "x.dump", bin_dir=pg_bin)
    assert not list(tmp_path.glob("*.dump*"))


def test_the_tool_version_is_read_from_its_own_output(pg_bin):
    assert backup.tool_major(find_tool("pg_dump", pg_bin)) == backup.tool_major(find_tool("pg_restore", pg_bin)) >= 16


@pytest.mark.parametrize("text,major", [("pg_dump (PostgreSQL) 16.15\n", 16), ("pg_dump (PostgreSQL) 16.13 (Ubuntu 16.13-1.pgdg24.04+1)\n", 16),
                                        ("pg_restore (PostgreSQL) 18.6", 18), ("pg_dump (PostgreSQL) 17beta2", 17), ("pg_dump (PostgreSQL) 9.6.24", 9),
                                        ("something else", None), ("", None)])
def test_the_client_version_is_read_from_every_known_form_of_its_output(text, major):
    assert backup.parse_major(text) == major
