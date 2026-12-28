"""Step 2.6: a V2 store moves into PostgreSQL and reconciles with V2 (balances for all 50 SKUs, and more).

V2's own code is the oracle: its balances, and its whole analysis, are compared with what the V3 engine
computes from the rows now in PostgreSQL.
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import psycopg
import pytest

from app.domain import engine
from app.domain.permissions import PermissionDenied, Role
from app.persistence import provision
from app.persistence import v2_migration
from app.persistence.db import connect, tenant_tx
from app.persistence.engine_loader import load_engine_store
from app.persistence.import_pipeline import SALES, ImportContext, run_import
from app.persistence.storage import LocalDirectoryStorage
from app.persistence.v2_migration import MigrationContext, MigrationError, MigrationMismatch, migrate_v2
from tests.support.legacy import legacy_logic, legacy_store
from tests.support.neutral import neutralize_report
from tests.support.scenarios import TODAY, assert_same_report, fresh_store, worked_store

APP = provision.APP


class Org:
    def __init__(self, urls):
        self.urls = urls
        with connect(urls[APP]) as c:
            self.user = str(c.execute("SELECT app_provision_user(%s, %s, 'M') AS id", (f"sub-{uuid.uuid4().hex}", f"{uuid.uuid4().hex[:8]}@x.test")).fetchone()["id"])
            self.tenant = str(c.execute("SELECT app_create_tenant(%s, 'Migration org', 'Migration store', 'America/Toronto', 'CAD') AS id", (self.user,)).fetchone()["id"])
            with tenant_tx(c, self.tenant, self.user):
                self.store = str(c.execute("SELECT id FROM stores").fetchone()["id"])
        self.conn = connect(urls[APP])

    def ctx(self, role=Role.OWNER):
        return MigrationContext(self.tenant, self.store, self.user, role)

    def migrate(self, path, storage=None, role=Role.OWNER):
        return migrate_v2(self.conn, self.ctx(role), path, storage)

    def sql(self, query, *params):
        with connect(self.urls["admin"]) as c:
            return c.execute(query, params).fetchall()

    def engine_store(self):
        return load_engine_store(self.conn, self.tenant, self.store, self.user)


@pytest.fixture
def org(database):
    o = Org(database)
    yield o
    o.conn.close()


def canonical(report: dict) -> dict:
    """Same rows, same values, whatever order they are listed in: PostgreSQL has no insertion order, so lists come back sorted."""
    out = {}
    for key, value in report.items():
        if isinstance(value, pd.DataFrame) and len(value):
            order = value.astype(str).sort_values(list(value.columns), kind="stable").index
            value = value.loc[order].reset_index(drop=True)
            for column in value.columns:
                if pd.api.types.is_integer_dtype(value[column]):                           # int or float is a storage detail
                    value[column] = value[column].astype("float64")
        out[key] = value
    return out


def assert_engine_parity(org, db, as_of, **kw):
    old = neutralize_report(legacy_logic.analyze(legacy_store.load(db), as_of, **kw))      # the oracle runs first, on V2's own data
    new = engine.analyze(org.engine_store(), as_of, **kw)
    assert_same_report(canonical(old), canonical(new))
    return new


# ---------------------------------------------------------------- the acceptance criterion

def test_the_demo_store_migrates_and_every_balance_equals_v2s(org, tmp_path):
    db = tmp_path / "v2.sqlite3"
    fresh_store(db)
    result = org.migrate(db)
    assert not result.replayed and result.summary["reconciliation"]["skus_compared"] == 50 and result.summary["reconciliation"]["stock_differences"] == 0
    expected = legacy_store.balances(db)
    actual = {r["sku"]: r["b"] for r in org.sql("SELECT sku, sum(quantity_delta) FILTER (WHERE affects_stock) AS b FROM ledger_entries WHERE store_id = %s GROUP BY sku", org.store)}
    assert len(expected) == 50 and {k: int(v) for k, v in actual.items()} == expected


def test_the_whole_v2_analysis_is_reproduced_from_the_migrated_rows(org, tmp_path):
    db = tmp_path / "v2.sqlite3"
    fresh_store(db)
    org.migrate(db)
    report = assert_engine_parity(org, db, TODAY, now_hour=9)
    assert len(report["skus"]) == 50 and len(report["order_lines"]) > 0                 # not vacuously equal


@pytest.mark.parametrize("seed", [1, 2, 5])
def test_a_worked_store_with_invoices_orders_counts_disposals_and_price_changes_migrates_exactly(org, tmp_path, seed):
    db = tmp_path / "v2.sqlite3"
    last = worked_store(db, seed=seed)
    result = org.migrate(db)
    tables = result.summary["reconciliation"]["tables"]
    assert tables["invoices"]["v2"] > 0 and tables["orders"]["v2"] > 0 and tables["counts"]["v2"] > 0 and tables["lots"]["v2"] > 0
    for as_of in (last, last + timedelta(days=1)):
        for hour in (9, 15):
            assert_engine_parity(org, db, as_of, now_hour=hour)


def test_history_never_counts_as_stock_and_daily_rows_carry_v3_scope_keys(org, tmp_path):
    db = tmp_path / "v2.sqlite3"
    worked_store(db, seed=1)
    org.migrate(db)
    history = org.sql("SELECT count(*) AS n FROM ledger_entries WHERE store_id = %s AND NOT affects_stock", org.store)[0]["n"]
    assert history > 1000 and org.sql("SELECT count(*) AS n FROM ledger_entries WHERE store_id = %s AND NOT affects_stock AND source_type <> 'history_import'", org.store)[0]["n"] == 0
    scopes = org.sql("SELECT scope_key FROM ledger_entries WHERE store_id = %s AND source_type = 'daily_import' LIMIT 1", org.store)
    assert scopes and scopes[0]["scope_key"].startswith("daily_import:2026-")
    assert org.sql("SELECT count(*) AS n FROM sales_complete_days WHERE store_id = %s", org.store)[0]["n"] == 3        # the 3 days of POS files


def test_the_v2_file_is_kept_and_the_migration_is_audited(org, tmp_path):
    db = tmp_path / "v2.sqlite3"
    fresh_store(db)
    storage = LocalDirectoryStorage(tmp_path / "blobs")
    result = org.migrate(db, storage)
    assert storage.get(org.tenant, f"migrations/{result.batch_id}/v2.sqlite3") == db.read_bytes()
    assert org.sql("SELECT count(*) AS n FROM audit_events WHERE tenant_id = %s AND action = 'migration.v2' AND entity_id = %s", org.tenant, result.batch_id)[0]["n"] == 1
    [batch] = org.sql("SELECT * FROM import_batches WHERE store_id = %s", org.store)
    assert batch["source_type"] == "v2_migration" and batch["status"] == "posted"


# ---------------------------------------------------------------- safety

def test_migrating_the_same_file_again_changes_nothing(org, tmp_path):
    db = tmp_path / "v2.sqlite3"
    fresh_store(db)
    first = org.migrate(db)
    entries = org.sql("SELECT count(*) AS n FROM ledger_entries WHERE store_id = %s", org.store)[0]["n"]
    again = org.migrate(db)
    assert again.replayed and again.batch_id == first.batch_id
    assert org.sql("SELECT count(*) AS n FROM ledger_entries WHERE store_id = %s", org.store)[0]["n"] == entries


def test_a_store_that_already_has_data_is_refused(org, tmp_path):
    a, b = tmp_path / "a.sqlite3", tmp_path / "b.sqlite3"
    fresh_store(a)
    worked_store(b, seed=2)
    org.migrate(a)
    with pytest.raises(MigrationError, match="already has data"):
        org.migrate(b)


def test_only_an_owner_may_migrate_and_nothing_is_written_otherwise(org, tmp_path):
    db = tmp_path / "v2.sqlite3"
    fresh_store(db)
    for role in (Role.MANAGER, Role.STAFF):
        with pytest.raises(PermissionDenied):
            org.migrate(db, role=role)
    assert org.sql("SELECT count(*) AS n FROM products WHERE store_id = %s", org.store)[0]["n"] == 0


def test_a_file_that_is_not_a_v2_store_is_refused(org, tmp_path):
    junk = tmp_path / "junk.sqlite3"
    junk.write_bytes(b"this is not sqlite")
    with pytest.raises(MigrationError, match="not a StockPilot V2"):
        org.migrate(junk)
    empty = tmp_path / "empty.sqlite3"
    sqlite3.connect(empty).close()
    with pytest.raises(MigrationError):
        org.migrate(empty)
    with pytest.raises(FileNotFoundError):
        org.migrate(tmp_path / "missing.sqlite3")


@pytest.mark.parametrize("tamper,message", [
    ("UPDATE movements SET source = 'mystery' WHERE rowid = (SELECT max(rowid) FROM movements)", "source V3 does not know"),
    ("UPDATE movements SET date = '2000-01-01' WHERE source = 'daily-csv'", "does not fit the baseline"),
    ("UPDATE products SET category = 'Nowhere' WHERE sku = (SELECT min(sku) FROM products)", "no policy"),
])
def test_a_damaged_v2_store_is_refused_and_leaves_nothing_behind(org, tmp_path, tamper, message):
    db = tmp_path / "v2.sqlite3"
    worked_store(db, seed=1)
    with sqlite3.connect(db) as c:
        c.execute(tamper)
    with pytest.raises(MigrationError, match=message):
        org.migrate(db)
    assert org.sql("SELECT (SELECT count(*) FROM products WHERE store_id = %s) + (SELECT count(*) FROM ledger_entries WHERE store_id = %s) + "
                   "(SELECT count(*) FROM import_batches WHERE store_id = %s) AS n", org.store, org.store, org.store)[0]["n"] == 0


def test_a_migration_that_does_not_reconcile_is_rolled_back(org, tmp_path, monkeypatch):
    db = tmp_path / "v2.sqlite3"
    fresh_store(db)
    real = v2_migration._entry_rows

    def lossy(data, ctx, batch_id):
        rows, skipped = real(data, ctx, batch_id)
        return [r for r in rows if r["kind"] != "sale"], skipped          # silently drops every sale

    monkeypatch.setattr(v2_migration, "_entry_rows", lossy)
    with pytest.raises(MigrationMismatch) as bad:
        org.migrate(db)
    assert any("ledger entries" in d or "stock of" in d for d in bad.value.differences)
    assert org.sql("SELECT (SELECT count(*) FROM products WHERE store_id = %s) + (SELECT count(*) FROM ledger_entries WHERE store_id = %s) AS n", org.store, org.store)[0]["n"] == 0
    monkeypatch.setattr(v2_migration, "_entry_rows", real)
    assert org.migrate(db).summary["reconciliation"]["stock_differences"] == 0          # the same store can then be migrated properly


def test_two_organisations_migrated_side_by_side_stay_apart(database, tmp_path):
    a, b = Org(database), Org(database)
    db_a, db_b = tmp_path / "a.sqlite3", tmp_path / "b.sqlite3"
    fresh_store(db_a)
    worked_store(db_b, seed=3)
    a.migrate(db_a)
    b.migrate(db_b)
    assert a.engine_store()["meta"]["last_completed_sales_day"] != b.engine_store()["meta"]["last_completed_sales_day"]
    assert len(a.engine_store()["invoices"]) != len(b.engine_store()["invoices"]) or len(a.engine_store()["movements"]) != len(b.engine_store()["movements"])
    other = load_engine_store(a.conn, b.tenant, b.store, b.user)                          # a's connection, b's ids: b's context is its own, still only b's rows
    assert len(other["products"]) == 50
    with connect(database[APP]) as c, tenant_tx(c, a.tenant, a.user):                     # but a's context cannot see b's store
        assert c.execute("SELECT count(*) AS n FROM products WHERE store_id = %s", (b.store,)).fetchone()["n"] == 0
    a.conn.close(); b.conn.close()


# ---------------------------------------------------------------- the migrated store keeps working in V3

NOW = lambda: datetime(2026, 10, 28, 15, 0, tzinfo=timezone.utc)


def test_a_daily_file_matching_what_v2_recorded_is_unchanged_and_a_new_day_posts(org, tmp_path):
    db = tmp_path / "v2.sqlite3"
    last = worked_store(db, seed=1)
    org.migrate(db)
    v2 = legacy_store.load(db)
    day = (TODAY + timedelta(days=1)).isoformat()
    rows = v2["movements"][(v2["movements"].source == "daily-csv") & (v2["movements"].kind == "sale") & (v2["movements"].date == day) & (v2["movements"].units > 0)]
    assert len(rows) > 5
    skus = list(v2["products"].sku)
    lines = {r.sku: r.units for r in rows.itertuples()}
    text = "date,sku,units_sold,unit_price\n" + "".join(f"{day},{s},{lines.get(s, 0)},{v2['products'].set_index('sku').loc[s, 'unit_price_cad']}\n" for s in skus)
    ctx = ImportContext(org.tenant, org.store, org.user, Role.OWNER)
    storage = LocalDirectoryStorage(tmp_path / "blobs")
    out = run_import(org.conn, ctx, storage, kind=SALES, filename="v2-day.csv", data=text.encode(), now_fn=NOW)
    assert out.status == "posted" and out.summary["created"] == 0 and out.summary["reversed"] == 0 and out.summary["unchanged"] >= len(rows)
    changed = text.replace(f"{day},{rows.iloc[0].sku},{rows.iloc[0].units},", f"{day},{rows.iloc[0].sku},{int(rows.iloc[0].units) + 1},", 1)
    out = run_import(org.conn, ctx, storage, kind=SALES, filename="v2-day-fixed.csv", data=changed.encode(), now_fn=NOW)
    assert out.status == "posted" and (out.summary["reversed"], out.summary["created"]) == (1, 1)         # V3 corrects a V2 row by reversal


# ---------------------------------------------------------------- details the parity tests cannot see

@pytest.fixture
def migrated(org, tmp_path):
    db = tmp_path / "v2.sqlite3"
    last = worked_store(db, seed=1)
    result = org.migrate(db)
    return org, db, last, result


def test_invoice_lots_point_at_their_receipt_and_cost_and_opening_lots_stand_alone(migrated):
    org, db, _, _ = migrated
    v2 = legacy_store.load(db)
    lots = {r["lot_id"]: r for r in org.sql("SELECT l.*, e.source_type AS entry_source, e.quantity_delta, e.unit_cost AS entry_cost "
                                            "FROM inventory_lots l LEFT JOIN ledger_entries e ON e.id = l.receipt_entry_id WHERE l.store_id = %s", org.store)}
    invoice_lots = [l for l in lots.values() if l["source_type"] == "invoice"]
    assert invoice_lots and any(l["source_type"] == "opening" for l in lots.values()) and len(lots) == len(v2["lots"])
    for l in invoice_lots:
        assert l["entry_source"] == "invoice" and l["unit_cost"] is not None and l["unit_cost"] == l["entry_cost"] and l["units"] == l["quantity_delta"]
    assert all(l["receipt_entry_id"] is None and l["unit_cost"] is None for l in lots.values() if l["source_type"] == "opening")


def test_every_count_points_at_the_adjustment_it_caused(migrated):
    org, db, _, _ = migrated
    rows = org.sql("SELECT c.*, e.kind, e.source_type, e.quantity_delta FROM counts c LEFT JOIN ledger_entries e ON e.id = c.entry_id WHERE c.store_id = %s", org.store)
    assert len(rows) == len(legacy_store.load(db)["counts"]) > 0
    for r in rows:
        if r["counted"] == r["expected"]:
            assert r["entry_id"] is None
        else:
            assert (r["kind"], r["source_type"], r["quantity_delta"]) == ("adjustment", "count", r["counted"] - r["expected"])
    v2 = legacy_store.load(db)["counts"].sort_values(["date", "sku", "counted_units"])
    loaded = org.engine_store()["counts"].sort_values(["date", "sku", "counted_units"])
    for column in ("date", "sku", "expected_units", "counted_units", "adjustment_units"):
        assert list(loaded[column]) == list(v2[column]), column


def test_the_price_history_starts_from_the_price_before_v2s_first_change(migrated):
    from app.domain.cost_history import PriceBook
    from app.persistence.engine_loader import _events
    org, db, last, _ = migrated
    v2 = legacy_store.load(db)
    change = v2["price_changes"].iloc[0]
    with tenant_tx(org.conn, org.tenant, org.user):
        book = PriceBook.from_events(_events(org.conn, org.store, "unit_price"))
    assert float(book.as_of(change.sku, date.fromisoformat(v2["meta"]["baseline_date"]))) == pytest.approx(change.old_price_cad)
    assert float(book.current(change.sku)) == pytest.approx(change.new_price_cad)


def test_a_disposal_linked_to_the_wrong_number_of_units_is_refused(org, tmp_path):
    db = tmp_path / "v2.sqlite3"
    worked_store(db, seed=1)
    with sqlite3.connect(db) as c:
        c.execute("UPDATE movement_lots SET units = units + 1")
    with pytest.raises(MigrationError, match="lot link covers"):
        org.migrate(db)


@pytest.mark.parametrize("tamper,message", [
    (lambda d: d["baseline"][0].update(closing_units=d["baseline"][0]["closing_units"] + 1), "stock of"),
    (lambda d: d["movements"].append({**next(m for m in d["movements"] if m["source"] == "daily-csv" and m["units"] > 0), "units": 1000}), "units from"),
    (lambda d: d["orders"].pop(), "orders: V2 has"),
    (lambda d: d["products"][0].update(unit_price=d["products"][0]["unit_price"] + 1), "price of"),
    (lambda d: d["products"][0].update(unit_cost=d["products"][0]["unit_cost"] + 1), "cost of"),
])
def test_the_reconciliation_notices_each_kind_of_difference(migrated, tamper, message):
    """Run the check against a V2 picture that no longer matches what was stored."""
    org, db, _, _ = migrated
    data = v2_migration._read_v2(db)
    tamper(data)
    with tenant_tx(org.conn, org.tenant, org.user):
        with pytest.raises(MigrationMismatch, match=message):
            v2_migration._reconcile(org.conn, org.ctx(), data, 0)


def test_the_engine_input_follows_later_changes_in_v3(migrated, tmp_path_factory):
    """After migration the data is V3's: corrections reverse, lots can be voided, costs and prices have their own history."""
    org, db, last, _ = migrated
    before = org.engine_store()
    day = (TODAY + timedelta(days=1)).isoformat()
    sale = before["movements"][(before["movements"].source == "daily_import") & (before["movements"].kind == "sale") & (before["movements"].date == day)].iloc[0]
    products = before["products"].set_index("sku")
    price = products.loc[sale.sku, "unit_price"]
    text = f"date,sku,units_sold,unit_price\n{day},{sale.sku},{int(sale.units) + 1},{price}\n"
    ctx = ImportContext(org.tenant, org.store, org.user, Role.OWNER)
    out = run_import(org.conn, ctx, LocalDirectoryStorage(tmp_path_factory.mktemp("fix")), kind=SALES, filename="fix.csv",
                     data=text.encode(), now_fn=NOW)
    assert out.status == "posted" and (out.summary["reversed"], out.summary["created"]) == (1, 1)
    after = org.engine_store()
    rows = after["movements"][(after["movements"].sku == sale.sku) & (after["movements"].date == day) & (after["movements"].kind == "sale")]
    assert list(rows.units) == [sale.units + 1] and len(after["movements"]) == len(before["movements"])       # the reversed row and the reversal are both gone from the picture
    lot = after["lots"].iloc[0]
    with psycopg.connect(org.urls["admin"], autocommit=True) as admin:
        admin.execute("UPDATE inventory_lots SET status = 'voided' WHERE store_id = %s AND lot_id = %s", (org.store, lot.lot_id))
        admin.execute("INSERT INTO value_events (tenant_id, store_id, attribute, sku, effective_on, new_value, source_type, actor_label) VALUES (%s,%s,'unit_cost',%s,'2030-01-01',77.7,'manual','t')",
                      (org.tenant, org.store, sale.sku))
        admin.execute("INSERT INTO value_events (tenant_id, store_id, attribute, sku, effective_on, new_value, source_type, actor_label) VALUES (%s,%s,'unit_price',%s,'2030-01-01',99.9,'manual','t')",
                      (org.tenant, org.store, sale.sku))
    changed = org.engine_store()
    assert lot.lot_id not in set(changed["lots"].lot_id) and len(changed["lots"]) == len(after["lots"]) - 1
    row = changed["products"].set_index("sku").loc[sale.sku]
    assert (row.unit_cost, row.unit_price) == (77.7, 99.9)


def test_the_command_line_migrates_prints_the_reconciliation_and_refuses_a_bad_file(org, database, tmp_path, monkeypatch, capsys):
    import importlib.util, json
    spec = importlib.util.spec_from_file_location("migrate_v2_script", __import__("pathlib").Path(__file__).resolve().parents[2] / "scripts" / "migrate_v2.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setenv("DATABASE_URL", database[APP])
    db = tmp_path / "v2.sqlite3"
    fresh_store(db)
    base = ["--tenant", org.tenant, "--store", org.store, "--user", org.user]
    assert script.main([str(db), *base, "--storage-dir", str(tmp_path / "blobs")]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["reconciliation"]["skus_compared"] == 50 and report["already_migrated"] is False
    assert script.main([str(db), *base]) == 0 and json.loads(capsys.readouterr().out)["already_migrated"] is True
    junk = tmp_path / "junk"
    junk.write_bytes(b"nope")
    assert script.main([str(junk), *base]) == 1 and "NOT MIGRATED" in capsys.readouterr().err
    stranger = str(uuid.uuid4())
    assert script.main([str(db), "--tenant", org.tenant, "--store", org.store, "--user", stranger]) == 2
