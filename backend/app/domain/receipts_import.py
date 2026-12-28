"""Daily goods-received file (V2's `daily_purchases_example.csv`) with lot tracking (audit fix #3).

Columns: date, sku, units_received, unit_cost (optional; V2's unit_cost_cad header still works),
best_before (optional, new).
Short-life SKUs get a lot for every row group. Rows without a best_before still post (the goods
arrived) but create an UNDATED lot that shows up as an exception until a date is entered.
Re-uploading a corrected file replaces earlier rows through ledger revisions (ADR 0003) and the
lots follow: superseded lots are voided and new ones created.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Iterable, Mapping

from .cost_history import CostBook
from .ledger import Ledger, LedgerError
from .legacy_names import pick
from .lots import Lot, LotBook
from .sales_import import _decimal

SOURCE_TYPE = "receipt_import"


@dataclass
class ReceiptsImportResult:
    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    ledger_summary: dict = field(default_factory=dict)
    lots_created: int = 0
    undated_lots: int = 0
    cost_events: int = 0


def _scope(day: date, sku: str) -> str:
    return f"{SOURCE_TYPE}:{day.isoformat()}:{sku}:receipt"


def post_daily_receipts(ledger: Ledger, lots: LotBook, raw_rows: Iterable[Mapping], *,
                        catalog: Mapping[str, bool], opening_date: date, store_today: date,
                        batch_id: str, costs: CostBook | None = None, actor: str = "") -> ReceiptsImportResult:
    """`catalog` maps every store SKU to whether its category tracks dates.

    When `costs` is given, the cost on each receipt becomes the product cost (with `actor` on record).
    """
    if costs is not None and not actor.strip():
        raise ValueError("an actor is required when product costs are updated")
    errors: list[str] = []
    warnings: list[str] = []
    groups: dict[tuple[date, str], dict] = {}
    ignored_dates = 0
    for number, raw in enumerate(raw_rows, start=1):
        sku = "" if raw.get("sku") is None else str(raw.get("sku")).strip()
        if not sku:
            errors.append(f"row {number}: sku is empty")
            continue
        try:
            day = date.fromisoformat(str(raw.get("date", "")).strip()[:10])
        except ValueError:
            errors.append(f"row {number}: date must be YYYY-MM-DD, got {raw.get('date')!r}")
            continue
        if day <= opening_date:
            errors.append(f"row {number}: {day} is not after the opening balance date {opening_date}")
            continue
        if day > store_today:
            errors.append(f"row {number}: {day} is in the future (store date is {store_today})")
            continue
        if sku not in catalog:
            errors.append(f"row {number}: {sku} is not in the catalogue; add the product mapping first")
            continue
        units = _decimal(raw.get("units_received"), "units_received", number, errors, allow_zero=True, required=True)
        cost = _decimal(pick(raw, "unit_cost"), "unit_cost", number, errors,
                        allow_zero=False, required=False, places=4)
        best_before = None
        text = raw.get("best_before")
        if text is not None and str(text).strip() not in ("", "nan", "NaT"):
            try:
                best_before = date.fromisoformat(str(text).strip()[:10])
            except ValueError:
                errors.append(f"row {number}: best_before must be YYYY-MM-DD, got {text!r}")
                continue
            if best_before < day:
                errors.append(f"row {number}: {sku} best-before {best_before} predates receipt {day}; hold for review")
                continue
        if units is None:
            continue
        if best_before is not None and not catalog[sku]:
            ignored_dates += 1
            best_before = None
        g = groups.setdefault((day, sku), {"units": Decimal(0), "value": Decimal(0), "no_cost": False, "lots": {}})
        g["units"] += units
        if cost is None:
            g["no_cost"] = True
        else:
            g["value"] += units * cost
        if units > 0:
            g["lots"][best_before] = g["lots"].get(best_before, Decimal(0)) + units
    if ignored_dates:
        warnings.append(f"{ignored_dates} row(s) had a best_before for a category that does not track dates; it was ignored")

    for (day, sku) in sorted(groups):                      # same receipt already booked from an invoice
        if ledger.live_entries(sku, day, source_type="invoice"):
            errors.append(f"{sku} on {day}: this receipt is already recorded from an invoice. Remove the duplicate row.")
    if errors:
        return ReceiptsImportResult(False, tuple(errors), tuple(warnings))

    rows = []
    for (day, sku), g in sorted(groups.items()):
        cost = (g["value"] / g["units"]).quantize(Decimal("0.0001")) if g["units"] > 0 and not g["no_cost"] else None
        rows.append((day, sku, g["units"], cost))
    try:
        summary = ledger.import_batch(batch_id, "receipt", rows, source_type=SOURCE_TYPE)
    except LedgerError as exc:
        return ReceiptsImportResult(False, (str(exc),), tuple(warnings))

    created = undated = cost_events = 0
    for (day, sku), g in sorted(groups.items()):
        scope = _scope(day, sku)
        live = ledger.effective(scope)
        if costs is not None and live is not None and live.unit_cost is not None:
            event = costs.set(sku, live.unit_cost, effective_on=day, source_type="receipt_import", actor=actor,
                              source_ref=batch_id, ledger_entry_id=live.entry_id, note="daily receipts file")
            cost_events += event is not None
        for entry in ledger.scope_entries(scope):          # lots of superseded entries are voided
            if live is None or entry.entry_id != live.entry_id:
                lots.void_for_entry(entry.entry_id, f"superseded by batch {batch_id}")
        if live is None or not catalog[sku]:
            continue
        wanted = sorted(g["lots"].items(), key=lambda kv: (kv[0] is None, kv[0] or date.min))
        existing = sorted(((l.best_before, l.units) for l in lots.live_for_entry(live.entry_id)),
                          key=lambda kv: (kv[0] is None, kv[0] or date.min))
        if wanted != existing:
            lots.void_for_entry(live.entry_id, f"replaced by batch {batch_id}")
            for index, (best_before, units) in enumerate(wanted, start=1):
                lots.add(Lot(f"LOT-{batch_id}-{day.isoformat()}-{sku}-{index}", sku, day, best_before, units,
                             live.unit_cost, SOURCE_TYPE, batch_id, live.entry_id))
                created += 1
                undated += best_before is None
    return ReceiptsImportResult(True, (), tuple(warnings), summary, created, undated, cost_events)
