"""Moving a StockPilot V2 store (its SQLite file) into PostgreSQL (plan step 2.6).

One transaction. The V2 file is read, mapped onto the V3 tables, and then RECONCILED against what V2 itself
computes: stock per SKU, row counts per table, units per movement source and kind, and the current cost and
price of every product. Any difference rolls everything back, so a store is either migrated and proven equal
or not migrated at all.

Mapping notes (V2 kept less than V3 does, so some things are reconstructed, and the report says which):
* V2's baseline becomes the opening entries; movements on or before the baseline day are history (they never
  affect stock); later movements keep their source (daily file, invoice, count, disposal, resolved POS line).
* Daily-file rows carry the scope keys V3 uses, so re-uploading a day later compares against them correctly.
* V2 stored zero-unit daily rows; V3 does not post zeros, so those are skipped (and counted).
* V2 kept only the latest cost, so each product gets one cost event dated at the baseline; price changes are
  kept as events.
* V2 recorded only the newest fully counted sales day; every day up to it is marked complete.
"""
from __future__ import annotations

import hashlib
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from ..domain.cost_history import CostBook, PriceBook
from ..domain.legacy_names import LEGACY_TO_NEUTRAL
from ..domain.permissions import PermissionDenied, Role
from .db import tenant_tx
from .engine_loader import _events
from .storage import ObjectStorage

SOURCE_MAP = {"historical-pos": ("sale", "history_import"), "historical-receipt": ("receipt", "history_import"),
              "invoice": ("receipt", "invoice"), "physical-count": ("adjustment", "count"), "resolved-pos": ("sale", "resolved_pos"),
              "verified-disposition": (None, "disposition"), "daily-csv": (None, "daily")}
OUT = ("sale", "waste", "donation", "surplus_sale")
MIGRATION_SOURCE = "v2_migration"


class MigrationError(Exception):
    """The V2 file cannot be migrated (or the target store is not empty). Nothing was changed."""


class MigrationMismatch(MigrationError):
    """The migrated data does not reconcile with V2. Nothing was changed."""

    def __init__(self, differences: list[str]):
        self.differences = differences
        super().__init__("migration does not reconcile with V2: " + "; ".join(differences[:10]))


@dataclass(frozen=True)
class MigrationContext:
    tenant_id: str
    store_id: str
    user_id: str
    role: Role


@dataclass
class MigrationResult:
    batch_id: str
    replayed: bool
    summary: dict = field(default_factory=dict)


def _dec(value, places=4):
    return None if value is None else Decimal(str(round(float(value), places)))


def _text(value):
    return None if value is None or str(value).strip() == "" else str(value)


def _read_v2(path: Path) -> dict:
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise MigrationError(f"cannot open the V2 file: {exc}") from None
    db.row_factory = sqlite3.Row
    try:
        tables = ["products", "suppliers", "supplier_items", "policies", "baseline", "movements", "movement_lots", "lots", "invoices",
                  "invoice_lines", "orders", "order_lines", "staged_issues", "counts", "markdowns", "price_changes"]
        data = {t: [{LEGACY_TO_NEUTRAL.get(k, k): v for k, v in dict(r).items()} for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}      # V2's *_cad names stop here
        data["meta"] = dict(db.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.Error as exc:
        raise MigrationError(f"this is not a StockPilot V2 database: {exc}") from None
    finally:
        db.close()
    if not data["products"] or "baseline_date" not in data["meta"]:
        raise MigrationError("this V2 database has no onboarded store (no products or baseline date)")
    unmanaged = sorted({p["category"] for p in data["products"]} - {p["category"] for p in data["policies"]})
    if unmanaged:
        raise MigrationError(f"no policy for product categories: {', '.join(unmanaged)}")
    return data


def v2_balances(data: dict) -> dict[str, int]:
    """Stock per SKU by V2's own rule: the baseline count plus every later movement."""
    stock = {r["sku"]: int(r["closing_units"]) for r in data["baseline"]}
    cutoff = data["meta"]["baseline_date"]
    for m in data["movements"]:
        if m["date"] > cutoff:
            stock[m["sku"]] += int(m["units"]) if m["kind"] in ("receipt", "adjustment") else -int(m["units"])
    return stock


def _entry_rows(data: dict, ctx: MigrationContext, batch_id: str) -> tuple[list[tuple], int]:
    cutoff = date.fromisoformat(data["meta"]["baseline_date"])
    lot_of = {}
    for link in data["movement_lots"]:
        if link["movement_id"] in lot_of:
            raise MigrationError(f"movement {link['movement_id']} is linked to more than one lot; V3 records one lot per disposal")
        lot_of[link["movement_id"]] = link
    cols = ("tenant_id", "store_id", "sku", "occurred_on", "kind", "quantity_delta", "unit_price", "unit_cost", "affects_stock", "source_type",
            "source_ref", "batch_id", "scope_key", "revision", "lot_id", "note", "created_by")
    rows, skipped = [], 0
    for r in data["baseline"]:
        rows.append((ctx.tenant_id, ctx.store_id, r["sku"], cutoff, "opening", Decimal(int(r["closing_units"])), None, None, True, "opening",
                     None, batch_id, None, 1, None, "", ctx.user_id))
    for m in data["movements"]:
        day, units, source = date.fromisoformat(m["date"]), int(m["units"]), m["source"]
        if source not in SOURCE_MAP:
            raise MigrationError(f"movement {m['movement_id']} has a source V3 does not know: {source!r}")
        kind, source_type = SOURCE_MAP[source]
        kind = kind or m["kind"]
        scope, ref, lot = None, m["movement_id"], None
        if source == "daily-csv":
            if units == 0:
                skipped += 1
                continue
            source_type = "daily_import" if kind == "sale" else "receipt_import"
            scope, ref = f"{source_type}:{day.isoformat()}:{m['sku']}:{kind}", None
        elif source == "invoice":
            ref = m["movement_id"].removeprefix("invoice:")
        elif source == "physical-count":
            ref = m["movement_id"].removeprefix("count:")
        elif source == "verified-disposition":
            link = lot_of.get(m["movement_id"])
            lot = link["lot_id"] if link else None
            if link and int(link["units"]) != units:
                raise MigrationError(f"movement {m['movement_id']}: the lot link covers {link['units']} of {units} units")
        if (day <= cutoff) != (source_type == "history_import"):       # V2 counts every movement after the baseline, so history may not be later
            raise MigrationError(f"movement {m['movement_id']} ({source}) is dated {day}, which does not fit the baseline {cutoff}")
        delta = Decimal(units) if kind in ("receipt", "adjustment") else -Decimal(units)
        rows.append((ctx.tenant_id, ctx.store_id, m["sku"], day, kind, delta, _dec(m["unit_price"]) if kind in OUT else None,
                     _dec(m["unit_cost"]) if kind not in OUT else None, source_type != "history_import", source_type, ref, batch_id, scope, 1,
                     lot, m["note"] or "", ctx.user_id))
    return [dict(zip(cols, r)) for r in rows], skipped


def _insert(conn, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0])
    with conn.cursor() as cur:
        cur.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})", [tuple(r[c] for c in cols) for r in rows])


def migrate_v2(conn: psycopg.Connection, ctx: MigrationContext, v2_path, storage: ObjectStorage | None = None) -> MigrationResult:
    """Migrate the V2 store file at `v2_path` into the (empty) store `ctx.store_id`. All or nothing."""
    if ctx.role is not Role.OWNER:
        raise PermissionDenied("only an owner may migrate a store")
    path = Path(v2_path)
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    key = f"v2-migration:{sha}"
    data = _read_v2(path)
    batch_id = str(uuid.uuid4())
    file_key = f"migrations/{batch_id}/v2.sqlite3"
    try:
        with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"import:{ctx.store_id}",))
            done = conn.execute("SELECT id, summary FROM import_batches WHERE store_id = %s AND idempotency_key = %s", (ctx.store_id, key)).fetchone()
            if done:
                return MigrationResult(str(done["id"]), True, done["summary"])
            for table in ("products", "ledger_entries", "suppliers", "purchase_orders", "invoices"):
                if conn.execute(f"SELECT 1 FROM {table} WHERE store_id = %s LIMIT 1", (ctx.store_id,)).fetchone():
                    raise MigrationError(f"the store already has data ({table}); migrate into an empty store")
            summary = _migrate(conn, ctx, data, batch_id, key, sha, file_key)
    except psycopg.Error as exc:
        raise MigrationError(f"the database refused the V2 data ({type(exc).__name__}): {exc}") from None
    if storage is not None:
        storage.put(ctx.tenant_id, file_key, raw)
    return MigrationResult(batch_id, False, summary)


def _migrate(conn, ctx, data: dict, batch_id: str, key: str, sha: str, file_key: str) -> dict:
    T, S = ctx.tenant_id, ctx.store_id
    cutoff = date.fromisoformat(data["meta"]["baseline_date"])
    tag = lambda row: {"tenant_id": T, "store_id": S, **row}
    conn.execute("INSERT INTO import_batches (id, tenant_id, store_id, source_type, file_key, file_sha256, idempotency_key, status, summary, created_by) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,'posted','{}',%s)", (batch_id, T, S, MIGRATION_SOURCE, file_key, sha, key, ctx.user_id))
    _insert(conn, "policies", [tag({k: p[k] for k in ("category", "low_days", "target_days", "high_days", "lead_days", "target_margin", "track_dates",
                                                       "silent_zero_days", "max_markdown_pct")}) for p in data["policies"]])
    _insert(conn, "products", [tag({"sku": p["sku"], "item_name": p["item_name"], "category": p["category"], "barcode": p["barcode"] or "",
                                    "unit": p["unit"], "unit_price": _dec(p["unit_price"]), "unit_cost": _dec(p["unit_cost"]),
                                    "price_sensitive": p["price_sensitive"], "tax_class": p["tax_class"]}) for p in data["products"]])
    _insert(conn, "suppliers", [tag({"supplier_id": s["supplier_id"], "supplier_name": s["supplier_name"], "supplier_type": s["supplier_type"],
                                     "order_weekdays": s["order_weekdays"], "delivery_weekdays": s["delivery_weekdays"], "order_cutoff": s["order_cutoff"],
                                     "minimum_order": _dec(s["minimum_order"], 2), "lead_days": s["lead_days"]}) for s in data["suppliers"]])
    _insert(conn, "supplier_items", [tag({"supplier_id": i["supplier_id"], "supplier_sku": i["supplier_sku"], "sku": i["sku"], "case_pack": i["case_pack"],
                                          "last_case_cost": _dec(i["last_case_cost"], 2), "preferred": i["preferred"]}) for i in data["supplier_items"]])
    entries, skipped = _entry_rows(data, ctx, batch_id)
    _insert(conn, "ledger_entries", entries)
    ids = {(r["source_type"], r["source_ref"]): r["id"] for r in conn.execute(
        "SELECT id, source_type, source_ref FROM ledger_entries WHERE store_id = %s AND batch_id = %s AND source_ref IS NOT NULL", (S, batch_id)).fetchall()}
    cost_of = {r["source_ref"]: r["unit_cost"] for r in conn.execute(
        "SELECT source_ref, unit_cost FROM ledger_entries WHERE store_id = %s AND source_type = 'invoice'", (S,)).fetchall()}

    lots = []
    for l in data["lots"]:
        line = l["lot_id"].removeprefix("LOT-")
        from_invoice = l["lot_id"].startswith("LOT-") and ("invoice", line) in ids
        lots.append(tag({"lot_id": l["lot_id"], "sku": l["sku"], "received_on": l["received_date"], "best_before": l["best_before"],
                         "units": Decimal(int(l["starting_units"])), "unit_cost": cost_of.get(line) if from_invoice else None,
                         "source_type": "invoice" if from_invoice else "opening", "source_ref": l["source_ref"],
                         "receipt_entry_id": ids[("invoice", line)] if from_invoice else None, "status": "active"}))
    _insert(conn, "inventory_lots", lots)
    _insert(conn, "lot_events", [tag({"lot_id": l["lot_id"], "event": "created", "detail": "migrated from V2", "actor": ctx.user_id}) for l in lots])

    _insert(conn, "purchase_orders", [tag({"order_id": o["order_id"], "supplier_id": o["supplier_id"], "created_on": o["created_date"],
                                           "delivery_on": o["delivery_date"], "status": o["status"], "notes": o["notes"]}) for o in data["orders"]])
    _insert(conn, "purchase_order_lines", [tag({"order_id": l["order_id"], "sku": l["sku"], "qty_ordered": Decimal(int(l["qty_ordered"])),
                                                "qty_received": Decimal(int(l["qty_received"])), "unit_cost": _dec(l["unit_cost"]),
                                                "case_pack": l["case_pack"]}) for l in data["order_lines"]])
    _insert(conn, "invoices", [tag({"invoice_id": i["invoice_id"], "supplier_id": i["supplier_id"], "invoice_no": i["invoice_no"],
                                    "invoice_date": i["invoice_date"], "source_name": i["source_name"], "status": i["status"],
                                    "order_id": _text(i["order_id"])}) for i in data["invoices"]])
    _insert(conn, "invoice_lines", [tag({"line_id": l["line_id"], "invoice_id": l["invoice_id"], "line_no": l["line_no"], "supplier_sku": l["supplier_sku"],
                                         "description": l["description"], "sku": _text(l["sku"]), "qty_billed": Decimal(int(l["qty_billed"])),
                                         "qty_received": None if l["qty_received"] is None else Decimal(int(l["qty_received"])),
                                         "unit_cost": _dec(l["unit_cost"]), "best_before": _text(l["best_before"]),
                                         "match_note": l["match_note"]}) for l in data["invoice_lines"]])
    _insert(conn, "quarantine_items", [tag({"issue_id": q["issue_id"], "issue_type": q["issue_type"], "source_ref": q["source_ref"] or "", "sku": q["sku"] or "",
                                            "day": q["date"], "description": q["description"] or "",
                                            "reported_qty": None if q["reported_qty"] is None else Decimal(int(q["reported_qty"])),
                                            "unit_price": _dec(q["unit_price"]),
                                            "reported_onhand": None if q["reported_onhand"] is None else Decimal(int(q["reported_onhand"])),
                                            "status": q["status"], "resolution": q["resolution"] or ""}) for q in data["staged_issues"]])
    _insert(conn, "counts", [tag({"sku": c["sku"], "counted_on": c["date"], "expected": Decimal(int(c["expected_units"])),
                                  "counted": Decimal(int(c["counted_units"])), "entry_id": ids.get(("count", c["count_id"])), "created_by": ctx.user_id})
                             for c in data["counts"]])
    _insert(conn, "markdown_labels", [tag({"markdown_id": m["markdown_id"], "day": m["date"], "sku": m["sku"], "lot_id": _text(m["lot_id"]),
                                           "old_price": _dec(m["old_price"]), "new_price": _dec(m["new_price"]),
                                           "qty_eligible": Decimal(int(m["qty_eligible"])), "status": m["status"], "note": m["note"]}) for m in data["markdowns"]])

    events = [tag({"attribute": "unit_cost", "sku": p["sku"], "effective_on": cutoff, "old_value": None, "new_value": _dec(p["unit_cost"]),
                   "source_type": "migration", "note": "V2 kept only the latest cost", "actor_user_id": ctx.user_id, "actor_label": "v2-migration"})
              for p in data["products"] if p["unit_cost"] is not None]
    changes: dict[str, list] = {}
    for c in sorted(data["price_changes"], key=lambda c: c["date"]):
        changes.setdefault(c["sku"], []).append(c)
    for p in data["products"]:
        first = changes.get(p["sku"], [None])[0]
        base = _dec(first["old_price"]) if first else _dec(p["unit_price"])
        events.append(tag({"attribute": "unit_price", "sku": p["sku"], "effective_on": min(cutoff, date.fromisoformat(first["date"])) if first else cutoff,
                           "old_value": None, "new_value": base, "source_type": "migration", "note": "price at the start of V2 history",
                           "actor_user_id": ctx.user_id, "actor_label": "v2-migration"}))
        for c in changes.get(p["sku"], []):
            events.append(tag({"attribute": "unit_price", "sku": p["sku"], "effective_on": c["date"], "old_value": _dec(c["old_price"]),
                               "new_value": _dec(c["new_price"]), "source_type": "migration", "note": c["note"] or "", "actor_user_id": ctx.user_id,
                               "actor_label": "v2-migration"}))
    _insert(conn, "value_events", events)
    last = date.fromisoformat(data["meta"]["last_completed_sales_day"])
    days = [cutoff + timedelta(days=n) for n in range(1, (last - cutoff).days + 1)]
    _insert(conn, "sales_complete_days", [tag({"day": d}) for d in days])

    summary = {"source": "v2", "store_name": data["meta"].get("store_name"), "baseline_date": cutoff.isoformat(), "last_complete_day": last.isoformat(),
               "zero_unit_rows_skipped": skipped, "complete_days": len(days),
               "rows": {"products": len(data["products"]), "entries": len(entries), "lots": len(lots), "invoices": len(data["invoices"]),
                        "orders": len(data["orders"]), "counts": len(data["counts"]), "quarantine": len(data["staged_issues"])}}
    summary["reconciliation"] = _reconcile(conn, ctx, data, skipped)
    conn.execute("UPDATE import_batches SET summary = %s WHERE store_id = %s AND id = %s", (Jsonb(summary), S, batch_id))
    conn.execute("INSERT INTO audit_events (tenant_id, store_id, actor_user_id, action, entity_type, entity_id, after_json) VALUES (%s,%s,%s,'migration.v2','import_batch',%s,%s)",
                 (T, S, ctx.user_id, batch_id, Jsonb({"rows": summary["rows"], "sha256": sha})))
    return summary


def _reconcile(conn, ctx, data: dict, skipped: int) -> dict:
    """Compare what is now in PostgreSQL with what V2 itself computes. Raises MigrationMismatch on any difference."""
    S = ctx.store_id
    bad: list[str] = []
    expected = v2_balances(data)
    actual = {r["sku"]: r["b"] for r in conn.execute("SELECT sku, COALESCE(sum(quantity_delta) FILTER (WHERE affects_stock), 0) AS b FROM ledger_entries "
                                                      "WHERE store_id = %s GROUP BY sku", (S,)).fetchall()}
    if set(expected) != set(actual):
        bad.append(f"SKUs differ: {sorted(set(expected) ^ set(actual))[:5]}")
    bad += [f"stock of {sku}: V2 {units}, PostgreSQL {actual.get(sku)}" for sku, units in sorted(expected.items()) if actual.get(sku) != units]

    count = lambda table: conn.execute(f"SELECT count(*) AS n FROM {table} WHERE store_id = %s", (S,)).fetchone()["n"]
    pairs = {"products": ("products", "products"), "suppliers": ("suppliers", "suppliers"), "supplier_items": ("supplier_items", "supplier_items"),
             "policies": ("policies", "policies"), "lots": ("lots", "inventory_lots"), "invoices": ("invoices", "invoices"),
             "invoice_lines": ("invoice_lines", "invoice_lines"), "orders": ("orders", "purchase_orders"), "order_lines": ("order_lines", "purchase_order_lines"),
             "staged_issues": ("staged_issues", "quarantine_items"), "counts": ("counts", "counts"), "markdowns": ("markdowns", "markdown_labels")}
    tables = {}
    for name, (v2, pg) in pairs.items():
        tables[name] = (len(data[v2]), count(pg))
        if tables[name][0] != tables[name][1]:
            bad.append(f"{name}: V2 has {tables[name][0]} rows, PostgreSQL {tables[name][1]}")
    want_entries = len(data["baseline"]) + len(data["movements"]) - skipped
    tables["ledger entries"] = (want_entries, count("ledger_entries"))
    if want_entries != tables["ledger entries"][1]:
        bad.append(f"ledger entries: expected {want_entries}, PostgreSQL {tables['ledger entries'][1]}")

    units: dict[tuple, int] = {}
    for m in data["movements"]:
        if m["source"] == "daily-csv" and int(m["units"]) == 0:
            continue
        key = (m["kind"], m["source"])
        units[key] = units.get(key, 0) + (abs(int(m["units"])) if m["kind"] != "adjustment" else int(m["units"]))
    sources = {"daily-csv": ("daily_import", "receipt_import"), "invoice": ("invoice",), "physical-count": ("count",), "resolved-pos": ("resolved_pos",),
               "verified-disposition": ("disposition",), "historical-pos": ("history_import",), "historical-receipt": ("history_import",)}
    for (kind, source), total in sorted(units.items()):
        got = conn.execute("SELECT COALESCE(sum(CASE WHEN kind = 'adjustment' THEN quantity_delta ELSE abs(quantity_delta) END), 0) AS n FROM ledger_entries "
                           "WHERE store_id = %s AND kind <> 'opening' AND kind = %s AND source_type = ANY(%s) AND (source_type <> 'history_import' OR %s)",
                           (S, kind, list(sources[source]), source.startswith("historical"))).fetchone()["n"]
        if got != total:
            bad.append(f"{kind} units from {source}: V2 {total}, PostgreSQL {got}")

    costs = CostBook.from_events(_events(conn, S, "unit_cost")).current_values()
    prices = PriceBook.from_events(_events(conn, S, "unit_price")).current_values()
    for p in data["products"]:
        if _dec(p["unit_price"]) != prices.get(p["sku"]):
            bad.append(f"price of {p['sku']}: V2 {p['unit_price']}, PostgreSQL {prices.get(p['sku'])}")
        if _dec(p["unit_cost"]) != costs.get(p["sku"]):
            bad.append(f"cost of {p['sku']}: V2 {p['unit_cost']}, PostgreSQL {costs.get(p['sku'])}")
    if bad:
        raise MigrationMismatch(bad)
    return {"skus_compared": len(expected), "stock_differences": 0, "tables": {k: {"v2": a, "postgres": b} for k, (a, b) in tables.items()}}
