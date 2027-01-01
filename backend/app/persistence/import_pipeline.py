"""Importing a daily file into PostgreSQL (plan step 2.5, ADR 0006/0007).

The business rules are NOT re-implemented in SQL. The pipeline loads the slice of stored state a file can
affect into the audited in-memory domain objects, runs the domain code on it, and writes back only what
changed, in ONE transaction:

    store the original  ->  lock the store  ->  load slice  ->  run domain rules  ->  save the difference

* **Idempotent.** An `Idempotency-Key` that was already used returns the first result without redoing
  anything (a different file under the same key is a conflict). Re-uploading identical content changes
  nothing in the ledger either, because the domain compares per scope; each upload still gets its own batch
  row, so the history shows what was received.
* **All or nothing.** Any rejection or error leaves the ledger, lots, costs and quarantine untouched; the
  attempt is recorded as a `failed` batch and the original file is kept for diagnosis.
* **One writer per store.** A transaction-scoped advisory lock serialises imports of the same store; the
  unique indexes of migration 0002 are the backstop.
* **The slice.** Only entries from the file's earliest day onwards (for the SKUs it touches) are loaded; the
  balance before that day stands in as one synthetic opening entry, so the non-negative-stock rule is
  checked exactly, without loading years of history.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable, Iterable

import psycopg
from psycopg.types.json import Jsonb

from ..domain.cost_history import CostBook, ValueEvent
from ..domain.csv_upload import CsvError, parse_csv
from ..domain.ledger import Entry, Ledger
from ..domain.lots import Lot, LotBook
from ..domain.permissions import PermissionDenied, Role, check_backdating
from ..domain.quarantine import Quarantine, QuarantineItem
from ..domain.receipts_import import post_daily_receipts
from ..domain.sales_import import FULL_STORE_DECLARED, LISTED_ONLY, DailySalesImporter, analyze_sales_file
from ..domain.store_clock import StoreClock
from ..observability.logs import event, get_logger
from .db import tenant_tx
from .storage import ObjectStorage, safe_filename

log = get_logger("imports")
SALES, RECEIPTS = "sales", "receipts"
SOURCE_TYPES = {SALES: "pos_daily", RECEIPTS: "receipts_daily"}
REQUIRED = {SALES: ("date", "sku", "units_sold"), RECEIPTS: ("date", "sku", "units_received")}


class IdempotencyConflict(Exception):
    """The same Idempotency-Key was used for a different upload."""


@dataclass(frozen=True)
class ImportContext:
    tenant_id: str
    store_id: str
    user_id: str
    role: Role
    request_id: str | None = None


@dataclass
class ImportOutcome:
    batch_id: str
    status: str                       # posted | failed
    replayed: bool
    summary: dict = field(default_factory=dict)


# ---------------------------------------------------------------- reading stored state

def _store_facts(conn, ctx, now_fn) -> dict:
    store = conn.execute("SELECT timezone, day_starts_at FROM stores WHERE id = %s", (ctx.store_id,)).fetchone()
    clock = StoreClock.from_config({"timezone": store["timezone"], "day_starts_at": store["day_starts_at"].strftime("%H:%M")}, now_fn)
    products = conn.execute(
        "SELECT p.sku, COALESCE(po.track_dates, 0) AS tracks FROM products p LEFT JOIN policies po "
        "ON po.tenant_id = p.tenant_id AND po.store_id = p.store_id AND po.category = p.category WHERE p.store_id = %s",
        (ctx.store_id,)).fetchall()
    opening = conn.execute("SELECT min(occurred_on) AS day FROM ledger_entries WHERE store_id = %s AND kind = 'opening'", (ctx.store_id,)).fetchone()["day"]
    return {"today": clock.today(), "tracks_dates": {r["sku"]: bool(r["tracks"]) for r in products}, "opening_date": opening}


def _entry(row) -> Entry:
    return Entry(row["id"], row["id"], row["sku"], row["occurred_on"], row["kind"], row["quantity_delta"], row["unit_price"],
                 row["unit_cost"], row["source_type"], str(row["batch_id"]) if row["batch_id"] else None, row["scope_key"],
                 row["revision"], row["reverses_entry_id"], row["affects_stock"], row["note"], row["source_ref"], row["lot_id"])


def _load_ledger(conn, ctx, skus: Iterable[str], since: date) -> Ledger:
    """Entries from `since` onwards for `skus`; everything earlier is one carried balance per SKU (days are always after the opening)."""
    skus = sorted(set(skus))
    carried = {r["sku"]: (since - timedelta(days=1), r["balance"]) for r in conn.execute(
        "SELECT s.sku, COALESCE(sum(e.quantity_delta) FILTER (WHERE e.affects_stock AND e.occurred_on < %s), 0) AS balance "
        "FROM unnest(%s::text[]) AS s(sku) LEFT JOIN ledger_entries e ON e.store_id = %s AND e.sku = s.sku GROUP BY s.sku",
        (since, skus, ctx.store_id)).fetchall()}
    rows = conn.execute("SELECT * FROM ledger_entries WHERE store_id = %s AND sku = ANY(%s) AND occurred_on >= %s ORDER BY id",
                        (ctx.store_id, skus, since)).fetchall()
    return Ledger.from_snapshot([_entry(r) for r in rows], carried=carried)


def _load_lots(conn, ctx, entry_ids: list[int]) -> LotBook:
    rows = conn.execute("SELECT * FROM inventory_lots WHERE store_id = %s AND receipt_entry_id = ANY(%s)", (ctx.store_id, entry_ids)).fetchall()
    return LotBook.from_lots([Lot(r["lot_id"], r["sku"], r["received_on"], r["best_before"], r["units"], r["unit_cost"], r["source_type"],
                                  r["source_ref"], r["receipt_entry_id"], r["status"]) for r in rows])


def _load_costs(conn, ctx, skus: Iterable[str]) -> CostBook:
    rows = conn.execute("SELECT * FROM value_events WHERE store_id = %s AND attribute = 'unit_cost' AND sku = ANY(%s) ORDER BY id",
                        (ctx.store_id, sorted(set(skus)))).fetchall()
    return CostBook.from_events([ValueEvent(r["id"], r["id"], r["attribute"], r["sku"], r["effective_on"], r["old_value"], r["new_value"],
                                            r["source_type"], r["source_ref"], r["ledger_entry_id"], r["actor_label"], r["note"],
                                            r["approved_by"], r["reverts_id"]) for r in rows])


def _load_quarantine(conn, ctx, days: Iterable[date]) -> Quarantine:
    rows = conn.execute("SELECT * FROM quarantine_items WHERE store_id = %s AND issue_type = 'unidentified_sale' AND day = ANY(%s)",
                        (ctx.store_id, sorted(set(days)))).fetchall()
    return Quarantine.from_items([QuarantineItem(r["issue_id"], r["issue_type"], r["source_ref"], r["sku"], r["day"], r["description"],
                                                 r["reported_qty"], r["unit_price"], r["reported_onhand"], r["status"], r["resolution"]) for r in rows])


# ---------------------------------------------------------------- writing the difference

def _save_entries(conn, ctx, batch_id: str, ledger: Ledger, first_new_id: int) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for e in (x for x in ledger.entries if x.entry_id >= first_new_id):
        row = conn.execute(
            "INSERT INTO ledger_entries (tenant_id, store_id, sku, occurred_on, kind, quantity_delta, unit_price, unit_cost, affects_stock, "
            "source_type, source_ref, batch_id, scope_key, revision, reverses_entry_id, lot_id, note, created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (ctx.tenant_id, ctx.store_id, e.sku, e.occurred_on, e.kind, e.delta, e.unit_price, e.unit_cost, e.affects_stock, e.source_type,
             e.source_ref, batch_id, e.scope_key, e.revision, mapping.get(e.reverses, e.reverses), e.lot_id, e.note, ctx.user_id)).fetchone()
        mapping[e.entry_id] = row["id"]
    return mapping


def _save_lots(conn, ctx, lots: LotBook, before_ids: dict[str, str], mapping: dict[int, int]) -> None:
    for lot in lots.lots(include_voided=True):
        if lot.lot_id not in before_ids:
            conn.execute("INSERT INTO inventory_lots (tenant_id, store_id, lot_id, sku, received_on, best_before, units, unit_cost, source_type, "
                         "source_ref, receipt_entry_id, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                         (ctx.tenant_id, ctx.store_id, lot.lot_id, lot.sku, lot.received_on, lot.best_before, lot.units, lot.unit_cost,
                          lot.source_type, lot.source_ref, mapping.get(lot.receipt_entry_id, lot.receipt_entry_id), lot.status))
        elif before_ids[lot.lot_id] != lot.status:
            conn.execute("UPDATE inventory_lots SET status = %s WHERE store_id = %s AND lot_id = %s", (lot.status, ctx.store_id, lot.lot_id))
    for lot_id, event, detail in lots.events:
        conn.execute("INSERT INTO lot_events (tenant_id, store_id, lot_id, event, detail, actor) VALUES (%s,%s,%s,%s,%s,%s)",
                     (ctx.tenant_id, ctx.store_id, lot_id, event, detail, ctx.user_id))


def _save_costs(conn, ctx, costs: CostBook, first_new_id: int, mapping: dict[int, int]) -> int:
    ids: dict[int, int] = {}
    written = 0
    for e in (x for x in costs.events if x.event_id >= first_new_id):
        row = conn.execute(
            "INSERT INTO value_events (tenant_id, store_id, attribute, sku, effective_on, old_value, new_value, source_type, source_ref, "
            "ledger_entry_id, actor_user_id, actor_label, note, approved_by, reverts_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (ctx.tenant_id, ctx.store_id, e.attribute, e.sku, e.effective_on, e.old_value, e.new_value, e.source_type, e.source_ref,
             mapping.get(e.ledger_entry_id, e.ledger_entry_id), ctx.user_id, e.actor, e.note, e.approved_by,
             ids.get(e.reverts, e.reverts))).fetchone()
        ids[e.event_id] = row["id"]
        written += 1
    return written


def _save_quarantine(conn, ctx, quarantine: Quarantine, before: dict[str, QuarantineItem]) -> int:
    changed = 0
    for item in quarantine.items():
        if before.get(item.issue_id) == item:
            continue
        conn.execute(
            "INSERT INTO quarantine_items (tenant_id, store_id, issue_id, issue_type, source_ref, sku, day, description, reported_qty, unit_price, "
            "reported_onhand, status, resolution) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (tenant_id, store_id, issue_id) DO UPDATE SET reported_qty = EXCLUDED.reported_qty, unit_price = EXCLUDED.unit_price "
            "WHERE quarantine_items.status = 'open'",
            (ctx.tenant_id, ctx.store_id, item.issue_id, item.issue_type, item.source_ref, item.sku, item.day, item.description,
             item.reported_qty, item.unit_price, item.reported_onhand, item.status, item.resolution))
        changed += 1
    return changed


def _audit(conn, ctx, action: str, batch_id: str, after: dict) -> None:
    conn.execute("INSERT INTO audit_events (tenant_id, store_id, actor_user_id, action, entity_type, entity_id, after_json, request_id) "
                 "VALUES (%s,%s,%s,%s,'import_batch',%s,%s,%s)", (ctx.tenant_id, ctx.store_id, ctx.user_id, action, batch_id, Jsonb(after), ctx.request_id))


# ---------------------------------------------------------------- the pipeline

def _lock(conn, ctx) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"import:{ctx.store_id}",))


def _find_batch(conn, ctx, key: str):
    return conn.execute("SELECT id, status, file_sha256, source_type, summary FROM import_batches WHERE store_id = %s AND idempotency_key = %s",
                        (ctx.store_id, key)).fetchone()


def _replay(row, sha: str, source_type: str, mode: str) -> ImportOutcome:
    if row["file_sha256"] != sha or row["source_type"] != source_type or row["summary"].get("mode") != mode:
        raise IdempotencyConflict("that Idempotency-Key was already used for a different upload")
    return ImportOutcome(str(row["id"]), row["status"], True, row["summary"])


def _first_day(rows: list[dict]) -> date | None:
    days = []
    for r in rows:
        try:
            days.append(date.fromisoformat(str(r.get("date", "")).strip()[:10]))
        except ValueError:
            pass
    return min(days) if days else None


def _check_dates(ctx, today: date, first_day: date | None) -> None:
    """Role limits on backdating. Future dates are left to the domain, which words that error better."""
    if first_day is not None and first_day <= today:
        check_backdating(ctx.role, first_day, today)


@dataclass(frozen=True)
class _Upload:
    batch_id: str
    key: str
    sha: str
    source_type: str
    kind: str
    mode: str
    meta: dict


def run_import(conn: psycopg.Connection, ctx: ImportContext, storage: ObjectStorage, *, kind: str, filename: str | None, data: bytes,
               idempotency_key: str | None = None, mode: str = LISTED_ONLY, now_fn: Callable[[], datetime] | None = None) -> ImportOutcome:
    """Import one uploaded CSV.

    Returns the outcome (`posted`, or `failed` with the reasons in `summary['errors']`). Raises `IdempotencyConflict`
    (the key belongs to a different upload) or `PermissionDenied` (backdating beyond the role's limit; nothing is stored).
    """
    if kind not in (SALES, RECEIPTS):
        raise ValueError(f"unknown import kind {kind!r}")
    if mode not in (LISTED_ONLY, FULL_STORE_DECLARED):
        raise ValueError(f"unknown mode {mode!r}")
    batch_id = str(uuid.uuid4())
    up = _Upload(batch_id, idempotency_key or f"auto:{batch_id}", hashlib.sha256(data).hexdigest(), SOURCE_TYPES[kind], kind,
                 mode if kind == SALES else LISTED_ONLY,
                 {"kind": kind, "mode": mode if kind == SALES else LISTED_ONLY, "filename": safe_filename(filename), "bytes": len(data),
                  "file_key": f"imports/{batch_id}/{safe_filename(filename)}"})
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        existing = _find_batch(conn, ctx, up.key)
        today = _store_facts(conn, ctx, now_fn)["today"]
    if existing:
        return _replay(existing, up.sha, up.source_type, up.mode)

    rows, parse_error = None, None
    try:
        rows = parse_csv(data, REQUIRED[kind])
    except CsvError as exc:
        parse_error = str(exc)
    if rows is not None:
        _check_dates(ctx, today, _first_day(rows))            # refused before anything is stored

    storage.put(ctx.tenant_id, up.meta["file_key"], data)       # the original is kept whatever happens next
    if parse_error is not None:
        return _record_failure(conn, ctx, up, {**up.meta, "errors": [parse_error]})
    try:
        return _import_in_transaction(conn, ctx, storage, up, rows, now_fn)
    except (IdempotencyConflict, PermissionDenied):
        raise
    except psycopg.Error as exc:                                  # rolled back; leave a trace, never under the client's key
        _record_failure(conn, ctx, replace(up, key=f"auto:{batch_id}"), {**up.meta, "errors": ["the file could not be saved"], "internal": type(exc).__name__})
        raise


def _record_failure(conn, ctx, up: _Upload, summary: dict) -> ImportOutcome:
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        _lock(conn, ctx)
        existing = _find_batch(conn, ctx, up.key)                 # a racing identical request may have recorded it already
        if existing:
            return _replay(existing, up.sha, up.source_type, up.mode)
        _insert_batch(conn, ctx, up, "failed", summary)
        _audit(conn, ctx, "import.failed", up.batch_id, {"errors": summary.get("errors", [])[:5]})
        event(log, logging.WARNING, "import rejected", batch_id=up.batch_id, kind=up.kind, reasons=len(summary.get("errors", [])))
    return ImportOutcome(up.batch_id, "failed", False, summary)


def _insert_batch(conn, ctx, up: _Upload, status: str, summary: dict) -> None:
    conn.execute("INSERT INTO import_batches (id, tenant_id, store_id, source_type, file_key, file_sha256, idempotency_key, status, summary, created_by) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (up.batch_id, ctx.tenant_id, ctx.store_id, up.source_type, up.meta["file_key"], up.sha, up.key, status, Jsonb(summary), ctx.user_id))


class _Rejected(Exception):
    def __init__(self, summary: dict):
        self.summary = summary


def _import_in_transaction(conn, ctx, storage, up: _Upload, rows, now_fn) -> ImportOutcome:
    try:
        with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
            _lock(conn, ctx)
            existing = _find_batch(conn, ctx, up.key)
            if existing:
                return _replay(existing, up.sha, up.source_type, up.mode)
            facts = _store_facts(conn, ctx, now_fn)
            _check_dates(ctx, facts["today"], _first_day(rows))
            if facts["opening_date"] is None:
                raise _Rejected({**up.meta, "errors": ["this store has no opening balance yet, so files cannot be imported"]})
            _insert_batch(conn, ctx, up, "posted", up.meta)         # first: ledger rows point at it
            summary = (_run_sales if up.kind == SALES else _run_receipts)(conn, ctx, up, rows, facts)
            conn.execute("UPDATE import_batches SET summary = %s WHERE store_id = %s AND id = %s", (Jsonb(summary), ctx.store_id, up.batch_id))
            _audit(conn, ctx, "import.posted", up.batch_id, {k: summary[k] for k in ("kind", "created", "reversed", "unchanged") if k in summary})
            outcome = ImportOutcome(up.batch_id, "posted", False, summary)
        event(log, logging.INFO, "import posted", batch_id=up.batch_id, kind=up.kind, **{k: summary[k] for k in ("created", "reversed", "unchanged") if k in summary})
        return outcome                                        # logged only once the transaction has committed
    except _Rejected as rejected:                                 # everything above rolled back, including the batch row
        return _record_failure(conn, ctx, up, rejected.summary)


def _run_sales(conn, ctx, up: _Upload, rows, facts) -> dict:
    catalog = set(facts["tracks_dates"])
    report = analyze_sales_file(rows, catalog, opening_date=facts["opening_date"], store_today=facts["today"], mode=up.mode)
    if not report.ok or not report.days:
        raise _Rejected({**up.meta, "errors": list(report.errors[:50]) or ["the file has no usable rows"], "warnings": list(report.warnings)})
    declared = bool(report.zero_fill_days)
    affected = catalog if declared else {r.sku for r in report.known_rows}
    ledger = _load_ledger(conn, ctx, affected, min(report.days))
    first_new = ledger._next_id
    complete = {r["day"] for r in conn.execute("SELECT day FROM sales_complete_days WHERE store_id = %s", (ctx.store_id,)).fetchall()}
    quarantine = _load_quarantine(conn, ctx, report.days)
    quarantine_before = {i.issue_id: i for i in quarantine.items()}
    importer = DailySalesImporter(ledger, catalog, facts["opening_date"], quarantine, complete)
    result = importer.post_file(up.batch_id, rows, store_today=facts["today"], mode=up.mode)
    if not result.ok:
        raise _Rejected({**up.meta, "errors": list(result.errors[:50]), "warnings": list(result.warnings)})
    _save_entries(conn, ctx, up.batch_id, ledger, first_new)
    added = sorted(importer.complete_days - complete)
    for day in added:
        conn.execute("INSERT INTO sales_complete_days (tenant_id, store_id, day) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (ctx.tenant_id, ctx.store_id, day))
    quarantined = _save_quarantine(conn, ctx, quarantine, quarantine_before)
    days = {d.isoformat(): {"status": r.status, "listed": r.listed, "missing": len(r.missing), "zeroed": len(r.zeroed)} for d, r in report.days.items()}
    return {**up.meta, **result.ledger_summary, "quarantined": quarantined, "unknown_skus": len(report.unknown), "days": days,
            "warnings": list(result.warnings), "complete_days_added": len(added)}


def _run_receipts(conn, ctx, up: _Upload, rows, facts) -> dict:
    tracks = facts["tracks_dates"]
    skus = {str(r.get("sku", "")).strip() for r in rows} & set(tracks)
    ledger = _load_ledger(conn, ctx, skus, _first_day(rows) or facts["today"])
    first_new = ledger._next_id
    lots = _load_lots(conn, ctx, [e.entry_id for e in ledger.entries if e.entry_id > 0])
    lots_before = {l.lot_id: l.status for l in lots.lots(include_voided=True)}
    costs = _load_costs(conn, ctx, skus)
    costs_first = costs._next_id
    result = post_daily_receipts(ledger, lots, rows, catalog=tracks, opening_date=facts["opening_date"], store_today=facts["today"],
                                 batch_id=up.batch_id, costs=costs, actor=ctx.user_id)
    if not result.ok:
        raise _Rejected({**up.meta, "errors": list(result.errors[:50]), "warnings": list(result.warnings)})
    mapping = _save_entries(conn, ctx, up.batch_id, ledger, first_new)
    _save_lots(conn, ctx, lots, lots_before, mapping)
    cost_events = _save_costs(conn, ctx, costs, costs_first, mapping)
    return {**up.meta, **result.ledger_summary, "lots_created": result.lots_created, "undated_lots": result.undated_lots,
            "cost_events": cost_events, "warnings": list(result.warnings)}
