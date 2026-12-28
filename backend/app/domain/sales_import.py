"""Daily sales file validation and posting (audit fix #1, ADR 0003 Q1).

V2 declared a sales day "complete" when the file had at least as many DISTINCT SKUs as the
catalogue has products (store.py:450-455). Unknown SKUs counted towards that number, so a file
with 40 real and 10 junk SKUs marked the day complete, which then fed silent-stockout alerts.

Rules implemented here:

* A day is COMPLETE only if (a) it has ended in the store's timezone and (b) either
  - mode `listed_only` (default): every catalogue SKU is listed in the file (zero-sales rows
    included). Unknown SKUs are ignored for this test, never counted. Or
  - mode `full_store_declared`: the uploader explicitly declares that every SKU that sold is
    listed, so SKUs not listed sold zero (their earlier entries are reversed, ADR 0003).
* An unfinished day (today or later) is never complete and never zeroes anything.
* Unknown SKUs are quarantined, not posted (needs a price to measure their impact).
* Any structural error (bad date, blank SKU, negative units...) rejects the whole file.
* "Last complete sales day" only advances through an UNBROKEN run of complete days from the
  opening balance: a missing day is unknown, not zero sales.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping

from .ledger import Ledger, LedgerError
from .legacy_names import pick
from .quarantine import UNKNOWN_SALE, Quarantine

LISTED_ONLY = "listed_only"
FULL_STORE_DECLARED = "full_store_declared"


@dataclass(frozen=True)
class SaleRow:
    day: date
    sku: str
    units: Decimal
    unit_price: Decimal | None


@dataclass(frozen=True)
class UnknownSale:
    sku: str
    day: date
    units: Decimal
    unit_price: Decimal
    possible_matches: tuple[str, ...] = ()


@dataclass(frozen=True)
class DayReport:
    day: date
    status: str                         # complete | partial | in_progress
    listed: int                         # catalogue SKUs present in the file for this day
    missing: tuple[str, ...]            # catalogue SKUs not listed (listed_only mode)
    zeroed: tuple[str, ...]             # catalogue SKUs treated as zero (declared mode)


@dataclass(frozen=True)
class SalesFileReport:
    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    days: Mapping[date, DayReport]
    known_rows: tuple[SaleRow, ...]
    unknown: tuple[UnknownSale, ...]
    zero_fill_days: Mapping[date, frozenset[str]]   # days where unlisted SKUs are zero (declared mode)

    @property
    def complete_days(self) -> frozenset[date]:
        return frozenset(d for d, r in self.days.items() if r.status == "complete")


def _decimal(text, field_name: str, row_no: int, errors: list[str], *, allow_zero: bool, required: bool,
             places: int = 3):
    if text is None or str(text).strip() == "" or str(text).strip().lower() == "nan":
        if required:
            errors.append(f"row {row_no}: {field_name} is required")
        return None
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation:
        errors.append(f"row {row_no}: {field_name} must be a number, got {text!r}")
        return None
    if not value.is_finite() or value < 0 or (value == 0 and not allow_zero):
        errors.append(f"row {row_no}: {field_name} must be {'zero or more' if allow_zero else 'greater than zero'}, got {text!r}")
        return None
    if value != value.quantize(Decimal(1).scaleb(-places)):
        errors.append(f"row {row_no}: {field_name} has more than {places} decimal places: {text!r}")
        return None
    return value


def analyze_sales_file(raw_rows: Iterable[Mapping], catalog: Iterable[str], *, opening_date: date,
                       store_today: date, mode: str = LISTED_ONLY) -> SalesFileReport:
    """Validate a daily sales file against the catalogue. Pure: changes nothing."""
    if mode not in (LISTED_ONLY, FULL_STORE_DECLARED):
        raise ValueError(f"unknown mode {mode!r}")
    catalog_set = frozenset(str(s).strip() for s in catalog)
    errors: list[str] = []
    warnings: list[str] = []
    if not catalog_set:
        errors.append("the store has no products")

    parsed: list[tuple[int, date, str, Decimal, Decimal | None]] = []
    for number, raw in enumerate(raw_rows, start=1):
        sku = "" if raw.get("sku") is None else str(raw.get("sku")).strip()
        if not sku or sku.lower() == "nan":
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
        units = _decimal(raw.get("units_sold"), "units_sold", number, errors, allow_zero=True, required=True)
        price_raw = pick(raw, "unit_price")
        price = _decimal(price_raw, "unit_price", number, errors, allow_zero=False, required=False, places=4)
        if units is None:
            continue
        parsed.append((number, day, sku, units, price))

    # Combine rows for the same day and SKU (quantity-weighted price), as V2 does.
    combined: dict[tuple[date, str], list] = {}
    for number, day, sku, units, price in parsed:
        entry = combined.setdefault((day, sku), [Decimal("0"), Decimal("0"), False, 0])
        entry[0] += units
        entry[3] += 1
        if price is None:
            entry[2] = True
        else:
            entry[1] += units * price
    duplicates = sum(1 for e in combined.values() if e[3] > 1)
    if duplicates:
        warnings.append(f"{duplicates} day/SKU pair(s) appeared on more than one row; quantities were added together")

    known: list[SaleRow] = []
    unknown: list[UnknownSale] = []
    upper_catalog: dict[str, list[str]] = {}
    for s in catalog_set:
        upper_catalog.setdefault(s.upper(), []).append(s)
    for (day, sku), (units, value, no_price, _) in sorted(combined.items()):
        price = (value / units).quantize(Decimal("0.0001")) if units > 0 and not no_price else None
        if sku in catalog_set:
            known.append(SaleRow(day, sku, units, price))
        elif units > 0:
            if price is None:
                errors.append(f"{sku} on {day} is not in the catalogue and needs a unit_price so its impact can be measured")
                continue
            unknown.append(UnknownSale(sku, day, units, price, tuple(sorted(upper_catalog.get(sku.upper(), [])))))
        # unknown SKU with zero units: nothing to quarantine

    days_in_file = sorted({day for (day, _sku) in combined})
    listed_by_day: dict[date, set[str]] = {d: set() for d in days_in_file}
    for r in known:
        listed_by_day[r.day].add(r.sku)
    reports: dict[date, DayReport] = {}
    zero_fill: dict[date, frozenset[str]] = {}
    for day in days_in_file:
        listed = listed_by_day[day]
        absent = tuple(sorted(catalog_set - listed))
        ended = day < store_today
        if errors:
            status = "partial"
        elif not ended:
            status = "in_progress"
        elif mode == FULL_STORE_DECLARED:
            status = "complete"
        else:
            status = "complete" if not absent else "partial"
        declared_complete = status == "complete" and mode == FULL_STORE_DECLARED
        zeroed = absent if declared_complete else ()
        if zeroed:
            zero_fill[day] = catalog_set
        reports[day] = DayReport(day, status, len(listed), () if declared_complete else absent, zeroed)
    return SalesFileReport(ok=not errors, errors=tuple(errors), warnings=tuple(warnings), days=reports,
                           known_rows=tuple(known), unknown=tuple(unknown), zero_fill_days=zero_fill)


def last_complete_sales_day(opening_date: date, complete_days: Iterable[date]) -> date:
    """Latest day D such that every day after the opening balance up to D is complete."""
    done = set(complete_days)
    last = opening_date
    while (last + timedelta(days=1)) in done:
        last += timedelta(days=1)
    return last


@dataclass
class ImportResult:
    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    report: SalesFileReport | None = None
    ledger_summary: dict = field(default_factory=dict)
    quarantined: int = 0


class DailySalesImporter:
    """Posts validated sales files to the ledger and tracks which days are complete.

    Reference implementation of the Phase 2 import service: everything in `post_file` happens
    or nothing does.
    """

    def __init__(self, ledger: Ledger, catalog: Iterable[str], opening_date: date, quarantine: Quarantine | None = None,
                 complete_days: Iterable[date] = ()):
        self.ledger = ledger
        self.catalog = frozenset(catalog)
        self.opening_date = opening_date
        self._complete: set[date] = set(complete_days)
        self.quarantine = quarantine if quarantine is not None else Quarantine()

    @property
    def complete_days(self) -> frozenset[date]:
        return frozenset(self._complete)

    @property
    def last_complete_sales_day(self) -> date:
        return last_complete_sales_day(self.opening_date, self._complete)

    @property
    def quarantined(self) -> tuple[UnknownSale, ...]:
        return tuple(UnknownSale(i.source_ref, i.day, i.reported_qty, i.unit_price)
                     for i in self.quarantine.open_items(UNKNOWN_SALE))

    def post_file(self, batch_id: str, raw_rows: Iterable[Mapping], *, store_today: date,
                  mode: str = LISTED_ONLY) -> ImportResult:
        report = analyze_sales_file(raw_rows, self.catalog, opening_date=self.opening_date,
                                    store_today=store_today, mode=mode)
        if not report.ok:
            return ImportResult(False, report.errors, report.warnings, report)
        rows = [(r.day, r.sku, r.units, r.unit_price) for r in report.known_rows]
        try:
            summary = self.ledger.import_batch(batch_id, "sale", rows, complete_days=dict(report.zero_fill_days))
        except LedgerError as exc:
            return ImportResult(False, (str(exc),), report.warnings, report)
        self._complete |= set(report.complete_days)
        for item in report.unknown:
            self.quarantine.add_unknown_sale(item.day, item.sku, item.units, item.unit_price)
        return ImportResult(True, (), report.warnings, report, summary, len(report.unknown))
