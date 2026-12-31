"""Step 2.5: a daily file goes object storage -> idempotent batch -> ledger, in PostgreSQL.

Acceptance: the same file twice changes nothing; a failed file writes nothing (and its original is kept).
The in-memory domain (already proven against V2) is the oracle for the database pipeline.
"""
from __future__ import annotations

import random
import threading
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.domain.cost_history import CostBook
from app.domain.ledger import Ledger
from app.domain.lots import LotBook
from app.domain.permissions import PermissionDenied, Role
from app.domain.quarantine import Quarantine
from app.domain.receipts_import import post_daily_receipts
from app.domain.sales_import import FULL_STORE_DECLARED, LISTED_ONLY, DailySalesImporter
from app.persistence import provision
from app.persistence.db import connect, tenant_tx
from app.persistence.import_pipeline import RECEIPTS, SALES, IdempotencyConflict, ImportContext, run_import
from app.persistence.storage import LocalDirectoryStorage

APP = provision.APP
OPEN = date(2026, 10, 22)
NOW = lambda: datetime(2026, 10, 28, 15, 0, tzinfo=timezone.utc)          # 11:00 in Toronto: the store's date is 2026-10-28
CATALOG = {"DRY1": "Dry", "DRY2": "Dry", "MILK": "Dairy"}
STOCK = Decimal("50")


class World:
    def __init__(self, urls, root, opened=True):
        self.urls, self.storage = urls, LocalDirectoryStorage(root)
        with connect(urls[APP]) as c:
            self.user = c.execute("SELECT app_provision_user(%s, %s, 'U') AS id", (f"sub-{uuid.uuid4().hex}", f"{uuid.uuid4().hex[:8]}@x.test")).fetchone()["id"]
            self.tenant = c.execute("SELECT app_create_tenant(%s, 'Import world', 'Import store', 'America/Toronto', 'CAD') AS id", (self.user,)).fetchone()["id"]
            with tenant_tx(c, self.tenant, self.user):
                self.store = c.execute("SELECT id FROM stores").fetchone()["id"]
                c.execute("INSERT INTO policies VALUES (%s,%s,'Dry',3,6,12,2,0.30,0,3,0.35)", (self.tenant, self.store))
                c.execute("INSERT INTO policies VALUES (%s,%s,'Dairy',3,6,12,2,0.30,1,3,0.35)", (self.tenant, self.store))
                for sku, category in CATALOG.items():
                    c.execute("INSERT INTO products (tenant_id, store_id, sku, item_name, category, unit_price, unit_cost) VALUES (%s,%s,%s,%s,%s,5,3)",
                              (self.tenant, self.store, sku, sku, category))
                    if opened:
                        c.execute("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type) "
                                  "VALUES (%s,%s,%s,%s,'opening',%s,'opening')", (self.tenant, self.store, sku, OPEN, STOCK))
        self.conn = connect(urls[APP])

    def ctx(self, role=Role.OWNER):
        return ImportContext(str(self.tenant), str(self.store), str(self.user), role)

    def run(self, kind, text, *, role=Role.OWNER, conn=None, **kw):
        data = text if isinstance(text, bytes) else text.encode()
        return run_import(conn or self.conn, self.ctx(role), self.storage, kind=kind, filename=kw.pop("filename", "file.csv"), data=data, now_fn=NOW, **kw)

    def sales(self, *rows, **kw):
        return self.run(SALES, "date,sku,units_sold,unit_price\n" + "".join(f"{d},{s},{u},{p}\n" for d, s, u, p in rows), **kw)

    def sql(self, query, *params):
        with connect(self.urls["admin"]) as c:
            cur = c.execute(query, params)
            return cur.fetchall() if cur.description else []

    def entries(self):
        return self.sql("SELECT count(*) AS n FROM ledger_entries WHERE store_id = %s", self.store)[0]["n"]

    def balance(self, sku):
        return self.sql("SELECT COALESCE(sum(quantity_delta), 0) AS b FROM ledger_entries WHERE store_id = %s AND sku = %s", self.store, sku)[0]["b"]

    def batches(self, status=None):
        return self.sql("SELECT * FROM import_batches WHERE store_id = %s" + (" AND status = %s" if status else "") + " ORDER BY created_at", self.store, *([status] if status else []))

    def live(self):
        """Live scopes: not reversed, not reversals."""
        rows = self.sql("SELECT scope_key, quantity_delta, COALESCE(unit_price, unit_cost) AS price FROM ledger_entries e WHERE store_id = %s AND scope_key IS NOT NULL "
                        "AND reverses_entry_id IS NULL AND NOT EXISTS (SELECT 1 FROM ledger_entries r WHERE r.reverses_entry_id = e.id)", self.store)
        return {r["scope_key"]: (r["quantity_delta"], r["price"]) for r in rows}


@pytest.fixture
def world(database, tmp_path):
    w = World(database, tmp_path / "store")
    yield w
    w.conn.close()


# ---------------------------------------------------------------- the two acceptance criteria

def test_a_file_posts_to_the_ledger_and_the_original_is_kept(world):
    text = "date,sku,units_sold,unit_price\n2026-10-23,DRY1,4,5.00\n2026-10-23,MILK,6,5.49\n"
    out = world.run(SALES, text, filename="pos 23.csv")
    assert out.status == "posted" and not out.replayed
    assert out.summary["created"] == 2 and out.summary["reversed"] == 0
    assert world.balance("DRY1") == STOCK - 4 and world.balance("MILK") == STOCK - 6 and world.balance("DRY2") == STOCK
    assert world.storage.get(world.tenant, out.summary["file_key"]) == text.encode()
    [batch] = world.batches()
    assert batch["status"] == "posted" and batch["file_sha256"] and str(batch["id"]) == out.batch_id
    assert world.sql("SELECT count(*) AS n FROM ledger_entries WHERE batch_id = %s", out.batch_id)[0]["n"] == 2


def test_the_same_file_twice_changes_nothing(world):
    text = "date,sku,units_sold,unit_price\n2026-10-23,DRY1,4,5.00\n2026-10-24,DRY1,2,5.00\n"
    first = world.run(SALES, text)
    after_first = world.entries()
    second = world.run(SALES, text)
    assert first.summary["created"] == 2 and second.status == "posted"
    assert (second.summary["created"], second.summary["reversed"], second.summary["unchanged"]) == (0, 0, 2)
    assert world.entries() == after_first and world.balance("DRY1") == STOCK - 6
    assert len(world.batches()) == 2                                       # each upload is on record


def test_a_correction_reverses_the_old_row_and_posts_the_new_one(world):
    world.sales(("2026-10-23", "DRY1", 4, "5.00"))
    out = world.sales(("2026-10-23", "DRY1", 7, "5.00"))
    assert (out.summary["created"], out.summary["reversed"]) == (1, 1)
    assert world.balance("DRY1") == STOCK - 7 and world.entries() == 3 + 3        # 3 openings + sale, reversal, revision 2
    assert world.live()["daily_import:2026-10-23:DRY1:sale"][0] == -7


def test_a_file_that_would_make_stock_negative_writes_nothing_but_is_recorded_and_kept(world):
    world.sales(("2026-10-23", "DRY1", 4, "5.00"))
    before = world.entries()
    text = "date,sku,units_sold,unit_price\n2026-10-24,DRY2,1,5.00\n2026-10-24,DRY1,999,5.00\n"
    out = world.run(SALES, text)
    assert out.status == "failed" and out.summary["errors"]
    assert world.entries() == before and world.balance("DRY2") == STOCK         # the valid first row was NOT written either
    assert world.storage.get(world.tenant, out.summary["file_key"]) == text.encode()
    assert [b["status"] for b in world.batches()] == ["posted", "failed"]
    assert world.run(SALES, "date,sku,units_sold,unit_price\n2026-10-24,DRY2,1,5.00\n").status == "posted"     # the next file is unaffected


@pytest.mark.parametrize("data,why", [(b"", "empty"), (b"\xff\xfe\x00bad", "not UTF-8"), (b"date,sku\n2026-10-23,DRY1\n", "missing column"),
                                      (b"date,sku,units_sold\n", "no rows"), (b"date,sku,units_sold\n2026-10-23,DRY1,abc\n", "bad number"),
                                      (b"date,sku,units_sold\n2026-10-30,DRY1,1\n", "future"), (b"date,sku,units_sold\n2026-10-22,DRY1,1\n", "on/before opening")])
def test_an_unreadable_or_invalid_file_is_rejected_whole_and_kept(world, data, why):
    out = world.run(SALES, data)
    assert out.status == "failed" and out.summary["errors"], why
    assert world.entries() == 3 and world.storage.exists(world.tenant, out.summary["file_key"])
    assert [b["status"] for b in world.batches()] == ["failed"]


# ---------------------------------------------------------------- sales rules reach the database

def test_unknown_items_are_quarantined_and_complete_days_recorded(world):
    rows = [("2026-10-23", s, 1, "5.00") for s in CATALOG] + [("2026-10-23", "MYSTERY", 3, "2.50")]
    out = world.sales(*rows)
    assert out.summary["quarantined"] == 1 and out.summary["unknown_skus"] == 1 and out.summary["complete_days_added"] == 1
    [q] = world.sql("SELECT * FROM quarantine_items WHERE store_id = %s", world.store)
    assert (q["issue_id"], q["status"], q["reported_qty"]) == ("DQ-UPLOAD-2026-10-23-MYSTERY", "open", Decimal("3.000"))
    assert [r["day"] for r in world.sql("SELECT day FROM sales_complete_days WHERE store_id = %s", world.store)] == [date(2026, 10, 23)]
    again = world.sales(*rows)
    assert again.summary["quarantined"] == 0 and len(world.sql("SELECT 1 FROM quarantine_items WHERE store_id = %s", world.store)) == 1
    world.sales(*[("2026-10-23", s, 1, "5.00") for s in CATALOG], ("2026-10-23", "MYSTERY", 5, "2.50"))          # a re-upload updates the still-open item
    assert world.sql("SELECT reported_qty FROM quarantine_items WHERE store_id = %s", world.store)[0]["reported_qty"] == Decimal("5.000")


def test_a_partial_day_is_not_complete_but_a_declared_day_zeroes_the_unlisted(world):
    out = world.sales(("2026-10-23", "DRY1", 2, "5.00"))
    assert out.summary["complete_days_added"] == 0 and world.sql("SELECT 1 FROM sales_complete_days WHERE store_id = %s", world.store) == []
    world.sales(*[("2026-10-24", s, 3, "5.00") for s in CATALOG])
    out = world.sales(("2026-10-24", "DRY1", 3, "5.00"), mode=FULL_STORE_DECLARED)
    assert out.summary["reversed"] == 2 and world.balance("DRY2") == STOCK and world.balance("MILK") == STOCK     # the unlisted two are now zero
    assert world.sql("SELECT count(*) AS n FROM sales_complete_days WHERE store_id = %s", world.store)[0]["n"] == 1


def test_a_correction_of_an_old_day_is_checked_against_the_stock_of_that_day(world):
    world.sales(("2026-10-23", "DRY1", 10, "5.00"))
    world.sales(("2026-10-25", "DRY1", 38, "5.00"))                        # leaves 2
    out = world.sales(("2026-10-23", "DRY1", 13, "5.00"))                  # would leave -1 on the 25th
    assert out.status == "failed" and "negative" in " ".join(out.summary["errors"]).lower()
    assert world.balance("DRY1") == STOCK - 48
    assert world.sales(("2026-10-23", "DRY1", 12, "5.00")).status == "posted"     # leaves exactly 0


# ---------------------------------------------------------------- receipts

def receipts(world, *rows, **kw):
    return world.run(RECEIPTS, "date,sku,units_received,unit_cost,best_before\n" + "".join(",".join(map(str, r)) + "\n" for r in rows), **kw)


def test_receipts_create_stock_lots_and_a_cost_history(world):
    out = receipts(world, ("2026-10-24", "DRY1", 10, "3.10", ""), ("2026-10-24", "MILK", 6, "4.30", "2026-10-31"), ("2026-10-25", "MILK", 4, "4.30", ""))
    assert out.status == "posted" and out.summary["lots_created"] == 2 and out.summary["undated_lots"] == 1 and out.summary["cost_events"] == 2
    assert world.balance("DRY1") == STOCK + 10 and world.balance("MILK") == STOCK + 10
    lots = world.sql("SELECT sku, received_on, best_before, units, status, receipt_entry_id FROM inventory_lots WHERE store_id = %s ORDER BY received_on", world.store)
    assert [(l["sku"], l["best_before"], l["units"], l["status"]) for l in lots] == [("MILK", date(2026, 10, 31), Decimal("6.000"), "active"),
                                                                                   ("MILK", None, Decimal("4.000"), "active")]
    assert all(l["receipt_entry_id"] for l in lots)
    costs = world.sql("SELECT sku, new_value, source_type, ledger_entry_id, actor_user_id FROM value_events WHERE store_id = %s ORDER BY id", world.store)
    assert {(c["sku"], c["new_value"]) for c in costs} == {("DRY1", Decimal("3.1000")), ("MILK", Decimal("4.3000"))} and all(c["ledger_entry_id"] for c in costs)
    assert all(str(c["actor_user_id"]) == str(world.user) for c in costs)


def test_the_same_receipts_file_twice_changes_nothing(world):
    rows = [("2026-10-24", "MILK", 6, "4.30", "2026-10-31"), ("2026-10-24", "DRY1", 10, "3.10", "")]
    receipts(world, *rows)
    entries, lots, events = world.entries(), len(world.sql("SELECT 1 FROM inventory_lots WHERE store_id = %s", world.store)), len(world.sql("SELECT 1 FROM value_events WHERE store_id = %s", world.store))
    out = receipts(world, *rows)
    assert (out.summary["created"], out.summary["reversed"], out.summary["lots_created"], out.summary["cost_events"]) == (0, 0, 0, 0)
    assert (world.entries(), len(world.sql("SELECT 1 FROM inventory_lots WHERE store_id = %s", world.store)), len(world.sql("SELECT 1 FROM value_events WHERE store_id = %s", world.store))) == (entries, lots, events)


def test_a_corrected_receipts_file_voids_the_old_lot_and_creates_the_new_one(world):
    receipts(world, ("2026-10-24", "MILK", 6, "4.30", "2026-10-31"))
    out = receipts(world, ("2026-10-24", "MILK", 8, "4.50", "2026-11-02"))
    assert (out.summary["reversed"], out.summary["created"], out.summary["lots_created"]) == (1, 1, 1)
    lots = world.sql("SELECT units, status, best_before FROM inventory_lots WHERE store_id = %s ORDER BY units", world.store)
    assert [(l["units"], l["status"]) for l in lots] == [(Decimal("6.000"), "voided"), (Decimal("8.000"), "active")]
    assert world.balance("MILK") == STOCK + 8
    assert sorted(e["event"] for e in world.sql("SELECT event FROM lot_events WHERE store_id = %s", world.store)) == ["created", "created", "voided"]
    assert [c["new_value"] for c in world.sql("SELECT new_value FROM value_events WHERE store_id = %s ORDER BY id", world.store)] == [Decimal("4.3000"), Decimal("4.5000")]


def test_receipts_with_an_unknown_sku_or_bad_date_write_nothing(world):
    out = receipts(world, ("2026-10-24", "DRY1", 10, "3.10", ""), ("2026-10-24", "NOPE", 1, "1", ""))
    assert out.status == "failed" and world.entries() == 3 and world.sql("SELECT 1 FROM value_events WHERE store_id = %s", world.store) == [] and world.sql("SELECT 1 FROM inventory_lots WHERE store_id = %s", world.store) == []
    out = receipts(world, ("2026-10-24", "MILK", 6, "4.30", "2026-10-20"))              # best-before earlier than receipt
    assert out.status == "failed" and world.entries() == 3


# ---------------------------------------------------------------- idempotency, locking, who may do what

def test_an_idempotency_key_replays_the_first_result_and_refuses_a_different_file(world):
    text = "date,sku,units_sold,unit_price\n2026-10-23,DRY1,4,5.00\n"
    first = world.run(SALES, text, idempotency_key="upload-1")
    again = world.run(SALES, text, idempotency_key="upload-1")
    assert again.replayed and again.batch_id == first.batch_id and again.status == "posted" and len(world.batches()) == 1
    with pytest.raises(IdempotencyConflict):
        world.run(SALES, text.replace(",4,", ",5,"), idempotency_key="upload-1")
    with pytest.raises(IdempotencyConflict):
        world.run(SALES, text, idempotency_key="upload-1", mode=FULL_STORE_DECLARED)
    assert world.balance("DRY1") == STOCK - 4 and len(world.batches()) == 1


def test_a_failed_upload_replays_as_failed_under_the_same_key(world):
    bad = "date,sku,units_sold\n2026-10-23,DRY1,999\n"
    first = world.run(SALES, bad, idempotency_key="k")
    again = world.run(SALES, bad, idempotency_key="k")
    assert first.status == again.status == "failed" and again.replayed and again.batch_id == first.batch_id and len(world.batches()) == 1


def test_simultaneous_identical_uploads_post_exactly_once(world):
    text = "date,sku,units_sold,unit_price\n" + "".join(f"2026-10-2{d},{s},2,5.00\n" for d in (3, 4, 5) for s in CATALOG)
    outcomes, errors = [], []

    def go():
        try:
            with connect(world.urls[APP]) as c:
                outcomes.append(world.run(SALES, text, conn=c))
        except Exception as exc:                                              # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and len(outcomes) == 5 and all(o.status == "posted" for o in outcomes)
    assert sum(o.summary["created"] for o in outcomes) == 9 and world.entries() == 3 + 9
    assert world.balance("DRY1") == STOCK - 6


def test_simultaneous_identical_keys_create_one_batch(world):
    text = "date,sku,units_sold,unit_price\n2026-10-23,DRY1,4,5.00\n"
    outcomes = []

    def go():
        with connect(world.urls[APP]) as c:
            outcomes.append(world.run(SALES, text, conn=c, idempotency_key="same"))

    threads = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert {o.batch_id for o in outcomes} == {outcomes[0].batch_id} and len(world.batches()) == 1 and world.entries() == 4


def test_staff_cannot_backdate_beyond_their_limit_and_nothing_is_stored(world):
    with pytest.raises(PermissionDenied):
        world.sales(("2026-10-23", "DRY1", 1, "5.00"), role=Role.STAFF)
    assert world.entries() == 3 and world.batches() == [] and not [p for p in world.storage.root.rglob("*") if p.is_file()]
    assert world.sales(("2026-10-27", "DRY1", 1, "5.00"), role=Role.STAFF).status == "posted"


def test_a_store_without_an_opening_balance_refuses_files(database, tmp_path):
    w = World(database, tmp_path / "s", opened=False)
    out = w.sales(("2026-10-23", "DRY1", 1, "5.00"))
    assert out.status == "failed" and "opening balance" in out.summary["errors"][0] and w.entries() == 0
    w.conn.close()


def test_another_tenants_files_and_rows_are_out_of_reach(database, tmp_path):
    a, b = World(database, tmp_path / "a"), World(database, tmp_path / "b")
    out = a.sales(("2026-10-23", "DRY1", 4, "5.00"))
    assert a.balance("DRY1") == STOCK - 4 and b.balance("DRY1") == STOCK and b.batches() == []
    assert not b.storage.exists(b.tenant, out.summary["file_key"])
    with pytest.raises(Exception):                                            # tenant B's context cannot be pointed at tenant A's store
        run_import(b.conn, ImportContext(str(b.tenant), str(a.store), str(b.user), Role.OWNER), b.storage, kind=SALES, filename="x.csv",
                   data=b"date,sku,units_sold,unit_price\n2026-10-23,DRY1,1,5\n", now_fn=NOW)
    assert a.balance("DRY1") == STOCK - 4
    a.conn.close(); b.conn.close()


# ---------------------------------------------------------------- the in-memory domain is the oracle

def random_file(rng):
    days = sorted(rng.sample(["2026-10-23", "2026-10-24", "2026-10-25", "2026-10-26", "2026-10-27"], rng.randint(1, 3)))
    rows = [(d, s, rng.choice([0, 1, 2, 3, 4, 9]), rng.choice(["5.00", "4.50"])) for d in days for s in CATALOG if rng.random() < 0.75]
    return rows or [(days[0], "DRY1", 1, "5.00")], rng.choice([LISTED_ONLY, LISTED_ONLY, FULL_STORE_DECLARED])


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_the_database_pipeline_agrees_with_the_in_memory_domain(world, seed):
    rng = random.Random(seed)
    ledger, lots, costs, quarantine = Ledger(), LotBook(), CostBook(), Quarantine()
    for sku in CATALOG:
        ledger.post_opening(sku, OPEN, STOCK)
    importer = DailySalesImporter(ledger, CATALOG, OPEN, quarantine)
    catalog_flags = {sku: category == "Dairy" for sku, category in CATALOG.items()}
    posted = failed = 0
    for step in range(14):
        if rng.random() < 0.3:
            rows = [(rng.choice(["2026-10-23", "2026-10-24", "2026-10-26"]), rng.choice(list(CATALOG)), rng.choice([0, 2, 5, 8]), rng.choice(["3.10", "3.40"]),
                     rng.choice(["", "2026-11-05", "2026-11-09"])) for _ in range(rng.randint(1, 4))]
            out = receipts(world, *rows)
            mem = post_daily_receipts(ledger, lots, [{"date": d, "sku": s, "units_received": u, "unit_cost": c, "best_before": b} for d, s, u, c, b in rows],
                                      catalog=catalog_flags, opening_date=OPEN, store_today=date(2026, 10, 28), batch_id=out.batch_id, costs=costs, actor=str(world.user))
            assert (out.status == "posted") == mem.ok, (seed, step, out.summary.get("errors"), mem.errors)
        else:
            rows, mode = random_file(rng)
            out = world.sales(*rows, mode=mode)
            mem = importer.post_file(out.batch_id, [{"date": d, "sku": s, "units_sold": u, "unit_price": p} for d, s, u, p in rows], store_today=date(2026, 10, 28), mode=mode)
            assert (out.status == "posted") == mem.ok, (seed, step, out.summary.get("errors"), mem.errors)
            if mem.ok:
                assert (out.summary["created"], out.summary["reversed"], out.summary["unchanged"]) == tuple(mem.ledger_summary[k] for k in ("created", "reversed", "unchanged"))
        posted += out.status == "posted"
        failed += out.status == "failed"
        assert {sku: world.balance(sku) for sku in CATALOG} == {sku: ledger.balance(sku) for sku in CATALOG}, (seed, step)
    live = {scope: (e.delta, e.unit_price if e.unit_price is not None else e.unit_cost)
            for scope in {e.scope_key for e in ledger.entries if e.scope_key} if (e := ledger.effective(scope))}
    assert world.live() == live
    by_date = lambda t: (t[0], t[1], t[2] or date.min, t[3], t[4])
    assert sorted(((l["sku"], l["received_on"], l["best_before"], l["units"], l["status"]) for l in world.sql("SELECT * FROM inventory_lots WHERE store_id = %s", world.store)), key=by_date) == \
        sorted(((l.sku, l.received_on, l.best_before, l.units, l.status) for l in lots.lots(include_voided=True)), key=by_date)
    assert sorted((c["sku"], c["effective_on"], c["new_value"]) for c in world.sql("SELECT * FROM value_events WHERE store_id = %s", world.store)) == \
        sorted((e.sku, e.effective_on, e.new_value) for e in costs.events)
    assert posted > 3


def test_history_entries_that_do_not_affect_stock_are_not_part_of_the_carried_balance(world):
    import psycopg
    with psycopg.connect(world.urls["admin"], autocommit=True) as c:
        c.execute("INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, source_type, affects_stock) "
                  "VALUES (%s,%s,'DRY1','2026-10-22','sale',-500,'history_import',false)", (world.tenant, world.store))
    assert world.sales(("2026-10-23", "DRY1", 4, "5.00")).status == "posted"
    assert world.sales(("2026-10-25", "DRY1", 4, "5.00")).status == "posted"      # a later slice starts after the first file
    assert world.sql("SELECT COALESCE(sum(quantity_delta) FILTER (WHERE affects_stock), 0) AS b FROM ledger_entries WHERE store_id = %s AND sku = 'DRY1'", world.store)[0]["b"] == STOCK - 8


def test_a_database_error_rolls_everything_back_is_traced_and_does_not_poison_the_clients_key(world, monkeypatch):
    import psycopg
    from app.persistence import import_pipeline
    real = import_pipeline._save_entries

    def broken(conn, ctx, batch_id, ledger, first_new):
        real(conn, ctx, batch_id, ledger, first_new)                    # rows are written, then the transaction fails
        raise psycopg.errors.UniqueViolation("simulated race")

    monkeypatch.setattr(import_pipeline, "_save_entries", broken)
    text = "date,sku,units_sold,unit_price\n2026-10-23,DRY1,4,5.00\n"
    with pytest.raises(psycopg.errors.UniqueViolation):
        world.run(SALES, text, idempotency_key="retry-me")
    assert world.entries() == 3 and world.balance("DRY1") == STOCK
    [trace] = world.batches("failed")
    assert trace["summary"]["internal"] == "UniqueViolation" and not trace["idempotency_key"].startswith("retry")
    monkeypatch.setattr(import_pipeline, "_save_entries", real)
    again = world.run(SALES, text, idempotency_key="retry-me")             # the same key works once the fault is gone
    assert again.status == "posted" and not again.replayed and world.balance("DRY1") == STOCK - 4
