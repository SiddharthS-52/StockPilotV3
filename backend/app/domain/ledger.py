"""Reference model of the append-only inventory ledger (ADR 0003, plan step 1.1).

This is an in-memory model that pins down the RULES the PostgreSQL implementation (Phase 2)
must follow. It has no persistence, no tenants and no database; those come later.

Rules enforced here:
* Entries are immutable and are only ever appended. There is no update or delete.
* A correction is a reversing entry plus (if needed) a new entry; the original stays.
* Stock = opening balance + stock-affecting entries, by business date. History imports
  (before the opening balance) never affect stock.
* Stock may never go negative on any business day. A rejected post changes nothing.
* A re-uploaded import is compared per scope (store/product/day/kind): equal -> no-op,
  different -> reverse the old entry and post the next revision.
* Backdated entries are allowed (validated forward) and flag earlier physical counts for review.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Iterable

OUT_KINDS = {"sale", "waste", "donation", "surplus_sale"}
IN_KINDS = {"receipt"}
SIGNED_KINDS = {"adjustment"}          # delta carries its own sign
ALL_KINDS = OUT_KINDS | IN_KINDS | SIGNED_KINDS | {"opening"}


class LedgerError(ValueError):
    pass


def _q(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.001"))


@dataclass(frozen=True)
class Entry:
    entry_id: int
    seq: int                      # stands in for recorded_at (transaction time)
    sku: str
    occurred_on: date             # business date in the store's timezone (valid time)
    kind: str
    delta: Decimal                # signed effect on stock
    unit_price: Decimal | None
    unit_cost: Decimal | None
    source_type: str              # opening | history_import | daily_import | invoice | count | disposition | reversal | manual
    batch_id: str | None = None
    scope_key: str | None = None  # same scope = same business fact (day, sku, kind, source)
    revision: int = 1
    reverses: int | None = None   # entry_id this entry cancels
    affects_stock: bool = True
    note: str = ""
    source_ref: str | None = None  # invoice line, count id, ...
    lot_id: str | None = None      # the lot a disposal is known to come from (step 1.8)


@dataclass(frozen=True)
class Count:
    sku: str
    counted_on: date
    expected: Decimal
    counted: Decimal
    seq: int
    entry_id: int | None


class Ledger:
    def __init__(self) -> None:
        self._entries: list[Entry] = []
        self._opening: dict[str, date] = {}
        self._counts: list[Count] = []
        self._seq = 0
        self._next_id = 0

    @classmethod
    def from_snapshot(cls, entries: list[Entry], *, carried: dict[str, tuple[date, Decimal]] | None = None) -> "Ledger":
        """Rebuild a ledger from stored entries (ordered by id), as a database repository does.

        `carried` gives, per SKU, a day and the stock balance AT THE START OF that day's slice: when only
        the entries from a certain day onwards were loaded, the earlier history is represented by one
        synthetic opening entry (negative id, never written back). Real opening entries come with `entries`.
        """
        ledger = cls()
        synthetic = [Entry(-(n + 1), 0, sku, day, "opening", balance, None, None, "opening")
                     for n, (sku, (day, balance)) in enumerate(sorted((carried or {}).items()))]
        loaded = synthetic + list(entries)
        ledger._entries = loaded
        ledger._opening = {e.sku: e.occurred_on for e in loaded if e.kind == "opening"}
        ledger._seq = max([e.seq for e in loaded], default=0)
        ledger._next_id = max([e.entry_id for e in loaded], default=0) + 1
        return ledger

    # ------------------------------------------------------------------ reads
    @property
    def entries(self) -> tuple[Entry, ...]:
        return tuple(self._entries)

    @property
    def counts(self) -> tuple[Count, ...]:
        return tuple(self._counts)

    def reversed_ids(self) -> set[int]:
        return {e.reverses for e in self._entries if e.reverses is not None}

    def balance(self, sku: str, as_of: date | None = None, known_at: int | None = None) -> Decimal:
        """Stock on `as_of` (business date, inclusive) as it was known at transaction time `known_at`."""
        total = Decimal("0.000")
        for e in self._entries:
            if e.sku != sku or not e.affects_stock:
                continue
            if as_of is not None and e.occurred_on > as_of:
                continue
            if known_at is not None and e.seq > known_at:
                continue
            total += e.delta
        return total

    def balances(self) -> dict[str, Decimal]:
        return {sku: self.balance(sku) for sku in self._opening}

    def effective(self, scope_key: str) -> Entry | None:
        """The live (non-reversed, non-reversal) entry for a scope, if any."""
        reversed_ids = self.reversed_ids()
        live = [e for e in self._entries
                if e.scope_key == scope_key and e.reverses is None and e.entry_id not in reversed_ids]
        return max(live, key=lambda e: e.revision) if live else None

    def live_entries(self, sku: str, on: date, *, source_type: str | None = None) -> list[Entry]:
        """Entries for a SKU and business day that are neither reversals nor reversed."""
        reversed_ids = self.reversed_ids()
        return [e for e in self._entries
                if e.sku == sku and e.occurred_on == on and e.reverses is None and e.entry_id not in reversed_ids
                and (source_type is None or e.source_type == source_type)]

    def scope_entries(self, scope_key: str) -> list[Entry]:
        """Every original (non-reversal) entry ever posted for a scope, oldest first."""
        return [e for e in self._entries if e.scope_key == scope_key and e.reverses is None]

    def current_seq(self) -> int:
        return self._seq

    # ------------------------------------------------------------------ writes
    def post_opening(self, sku: str, on: date, units) -> Entry:
        if sku in self._opening:
            raise LedgerError(f"{sku} already has an opening balance")
        entry = self._append_all([self._new(sku=sku, occurred_on=on, kind="opening", delta=_q(units),
                                            source_type="opening")], opening_override={sku: on})[0]
        return entry

    def post(self, sku: str, on: date, kind: str, units, *, source_type: str, unit_price=None,
             unit_cost=None, batch_id: str | None = None, note: str = "", source_ref: str | None = None,
             lot_id: str | None = None) -> Entry:
        """Append one stock-affecting entry (invoice line, disposition, manual adjustment...)."""
        return self.post_many([dict(sku=sku, on=on, kind=kind, units=units, source_type=source_type,
                                    unit_price=unit_price, unit_cost=unit_cost, batch_id=batch_id, note=note,
                                    source_ref=source_ref, lot_id=lot_id)])[0]

    def post_many(self, specs: list[dict]) -> list[Entry]:
        """Append several stock entries as ONE atomic unit: all are written or none are.

        Each spec: sku, on, kind, units, source_type and optionally unit_price, unit_cost,
        batch_id, note, source_ref, lot_id. The non-negative-stock rule is checked on the combined result.
        A (source_type, source_ref) pair can be posted only once while its entry is live, so the same
        invoice line or document can never be received twice; reversing the entry frees the pair.
        """
        seq0, id0 = self._seq, self._next_id
        try:
            self._check_sources_unused(specs)
            entries = [self._entry_for(sp["sku"], sp["on"], sp["kind"], sp["units"], sp["source_type"],
                                       sp.get("unit_price"), sp.get("unit_cost"), sp.get("batch_id"), None, 1,
                                       sp.get("note", ""), sp.get("source_ref"), sp.get("lot_id")) for sp in specs]
            return self._append_all(entries)
        except LedgerError:
            self._seq, self._next_id = seq0, id0
            raise

    def post_history(self, sku: str, on: date, kind: str, units, *, unit_price=None, unit_cost=None) -> Entry:
        """Pre-opening movements kept for demand analysis only; they never change stock."""
        return self.post_history_many([dict(sku=sku, on=on, kind=kind, units=units, unit_price=unit_price,
                                            unit_cost=unit_cost)])[0]

    def post_history_many(self, specs: list[dict]) -> list[Entry]:
        """Bulk form of `post_history`: all or nothing, one pass."""
        seq0, id0 = self._seq, self._next_id
        try:
            for sp in specs:
                if sp["sku"] not in self._opening or sp["on"] > self._opening[sp["sku"]]:
                    raise LedgerError("history must be dated on or before the opening balance")
            entries = [self._new(sku=sp["sku"], occurred_on=sp["on"], kind=sp["kind"],
                                 delta=self._signed(sp["kind"], sp["units"]), source_type="history_import",
                                 unit_price=_opt(sp.get("unit_price")), unit_cost=_opt(sp.get("unit_cost")),
                                 affects_stock=False) for sp in specs]
            return self._append_all(entries) if entries else []
        except LedgerError:
            self._seq, self._next_id = seq0, id0
            raise

    def lot_links(self) -> list[tuple[int, str, Decimal]]:
        """(entry id, lot id, units) for live disposals that are known to come from a specific lot."""
        reversed_ids = self.reversed_ids()
        return [(e.entry_id, e.lot_id, abs(e.delta)) for e in self._entries
                if e.lot_id and e.reverses is None and e.entry_id not in reversed_ids]

    def reverse(self, entry_id: int, *, reason: str) -> Entry:
        original = next((e for e in self._entries if e.entry_id == entry_id), None)
        if original is None:
            raise LedgerError("unknown entry")
        if original.reverses is not None or original.kind == "opening":
            raise LedgerError("reversal and opening entries cannot be reversed; post a new entry instead")
        if entry_id in self.reversed_ids():
            raise LedgerError("entry is already reversed")
        reversal = self._new(sku=original.sku, occurred_on=original.occurred_on, kind=original.kind,
                             delta=-original.delta, source_type="reversal", unit_price=original.unit_price,
                             unit_cost=original.unit_cost, reverses=entry_id, affects_stock=original.affects_stock,
                             scope_key=original.scope_key, revision=original.revision, note=reason)
        return self._append_all([reversal])[0]

    def import_batch(self, batch_id: str, kind: str, rows: Iterable[tuple], *, source_type: str = "daily_import",
                     complete_days: dict[date, set[str]] | None = None) -> dict:
        """Post a daily file of (date, sku, units, unit_price_or_cost) rows. All-or-nothing.

        Per scope (day, sku, kind): same quantity and price -> unchanged; different -> the old entry
        is reversed and the next revision posted; zero -> old entry reversed, nothing new.
        `complete_days` maps a date to the full SKU set a file covered; SKUs of those days that
        are absent from the file are treated as zero (their live entries are reversed).
        """
        aggregated: dict[tuple[date, str], list] = {}
        for on, sku, units, price in rows:
            qty = _q(units)
            if qty < 0:
                raise LedgerError("units cannot be negative")
            acc = aggregated.setdefault((on, sku), [Decimal("0"), Decimal("0"), False])
            acc[0] += qty
            if price is None:
                acc[2] = True                      # any row without a price -> no price recorded
            else:
                acc[1] += qty * Decimal(str(price))
        wanted: dict[tuple[date, str], tuple[Decimal, Decimal | None]] = {}
        for (on, sku), (qty, value, missing_price) in aggregated.items():
            # quantity-weighted price, as V2 does for several rows of the same day and SKU
            price = (value / qty).quantize(Decimal("0.0001")) if qty > 0 and not missing_price else None
            wanted[(on, sku)] = (qty, price)
        for on, skus in (complete_days or {}).items():
            for sku in skus:
                wanted.setdefault((on, sku), (Decimal("0.000"), None))

        new_entries: list[Entry] = []
        summary = {"created": 0, "reversed": 0, "unchanged": 0}
        seq = self._seq
        next_id = self._next_id
        pending: list[Entry] = []
        for (on, sku), (qty, price) in sorted(wanted.items()):
            scope = f"{source_type}:{on.isoformat()}:{sku}:{kind}"
            live = self.effective(scope)
            same = (live is not None and abs(live.delta) == qty and _price_of(live, kind) == price) or \
                   (live is None and qty == 0)
            if same:
                summary["unchanged"] += 1
                continue
            if live is not None:
                seq += 1
                next_id += 1
                pending.append(Entry(next_id - 1, seq, sku, on, kind, -live.delta, live.unit_price, live.unit_cost,
                                     "reversal", batch_id, scope, live.revision, live.entry_id, True,
                                     f"superseded by batch {batch_id}"))
                summary["reversed"] += 1
            if qty > 0:
                seq += 1
                next_id += 1
                revision = (live.revision + 1) if live else self._next_revision(scope)
                pending.append(Entry(next_id - 1, seq, sku, on, kind, self._signed(kind, qty),
                                     price if kind in OUT_KINDS else None, price if kind in IN_KINDS else None,
                                     source_type, batch_id, scope, revision))
                summary["created"] += 1
        if pending:
            self._commit(pending)
        return summary

    def record_count(self, sku: str, counted_on: date, counted_units) -> Count:
        """Physical count as of a business day. Expected stock is the balance on THAT day."""
        counted = _q(counted_units)
        if counted < 0:
            raise LedgerError("a count cannot be negative")
        expected = self.balance(sku, as_of=counted_on)
        delta = counted - expected
        entry_id = None
        if delta != 0:
            entry_id = self.post(sku, counted_on, "adjustment", delta, source_type="count",
                                 note=f"count {counted} vs expected {expected}").entry_id
        count = Count(sku, counted_on, expected, counted, self._seq, entry_id)
        self._counts.append(count)
        return count

    def counts_needing_review(self) -> list[Count]:
        """Counts overtaken by a later-recorded entry dated on or before the count day."""
        stale = []
        for c in self._counts:
            own = c.entry_id
            for e in self._entries:
                if (e.sku == c.sku and e.affects_stock and e.occurred_on <= c.counted_on and e.seq > c.seq
                        and e.entry_id != own and e.reverses != own):
                    stale.append(c)
                    break
        return stale

    # ------------------------------------------------------------------ internals
    def _signed(self, kind: str, units) -> Decimal:
        qty = _q(units)
        if kind in OUT_KINDS:
            if qty < 0:
                raise LedgerError(f"{kind} units must be positive")
            return -qty
        if kind in IN_KINDS:
            if qty < 0:
                raise LedgerError(f"{kind} units must be positive")
            return qty
        if kind in SIGNED_KINDS:
            return qty
        raise LedgerError(f"unknown kind {kind}")

    def _next_revision(self, scope: str) -> int:
        return 1 + max((e.revision for e in self._entries if e.scope_key == scope and e.reverses is None), default=0)

    def _new(self, **fields) -> Entry:
        self._seq += 1
        base = dict(entry_id=self._next_id, seq=self._seq, unit_price=None, unit_cost=None)
        self._next_id += 1
        base.update(fields)
        return Entry(**base)

    def _check_sources_unused(self, specs: list[dict]) -> None:
        wanted = [(sp["source_type"], sp["source_ref"]) for sp in specs if sp.get("source_ref") is not None]
        if not wanted:
            return
        if len(set(wanted)) != len(wanted):
            raise LedgerError("the same source reference appears twice in one posting")
        reversed_ids = self.reversed_ids()
        live = {(e.source_type, e.source_ref) for e in self._entries
                if e.source_ref is not None and e.reverses is None and e.entry_id not in reversed_ids}
        clash = [w for w in wanted if w in live]
        if clash:
            raise LedgerError(f"{clash[0][0]} {clash[0][1]} was already posted")

    def _entry_for(self, sku, on, kind, units, source_type, unit_price, unit_cost, batch_id, scope, revision, note,
                   source_ref=None, lot_id=None):
        return self._new(sku=sku, occurred_on=on, kind=kind, delta=self._signed(kind, units),
                         source_type=source_type, unit_price=_opt(unit_price), unit_cost=_opt(unit_cost),
                         batch_id=batch_id, scope_key=scope, revision=revision, note=note, source_ref=source_ref,
                         lot_id=lot_id)

    def _append_all(self, entries: list[Entry], opening_override: dict[str, date] | None = None) -> list[Entry]:
        # _new() already advanced the sequence; roll it back if validation fails
        start_seq, start_id = self._seq - len(entries), self._next_id - len(entries)
        try:
            self._commit(entries, opening_override)
        except LedgerError:
            self._seq, self._next_id = start_seq, start_id
            raise
        return entries

    def _commit(self, entries: list[Entry], opening_override: dict[str, date] | None = None) -> None:
        opening = {**self._opening, **(opening_override or {})}
        trial = self._entries + entries
        for e in entries:
            if e.affects_stock and e.kind != "opening":
                if e.sku not in opening:
                    raise LedgerError(f"{e.sku} has no opening balance")
                if e.occurred_on < opening[e.sku]:
                    raise LedgerError(f"{e.sku}: stock entries must be dated on or after the opening balance")
                if e.occurred_on == opening[e.sku] and e.kind != "adjustment":
                    # the opening balance already includes that day's movements; only a count may correct it
                    raise LedgerError(f"{e.sku}: {e.kind} entries must be dated after the opening balance day "
                                      f"{opening[e.sku]} (use a count to correct the opening day)")
        touched = {e.sku for e in entries if e.affects_stock}          # history-only posts need no stock check
        totals: dict[str, dict[date, Decimal]] = {}
        if touched:
            for e in trial:                                              # one pass over the ledger
                if e.affects_stock and e.sku in touched:
                    by_day = totals.setdefault(e.sku, {})
                    by_day[e.occurred_on] = by_day.get(e.occurred_on, Decimal("0")) + e.delta
        for sku in sorted(totals):
            running = Decimal("0.000")
            for day in sorted(totals[sku]):
                running += totals[sku][day]
                if running < 0:
                    raise LedgerError(f"{sku} would have negative stock on {day} ({running}). Nothing was saved.")
        self._entries = trial
        self._opening = opening
        # keep sequence consistent with the highest entry written
        self._seq = max(self._seq, max(e.seq for e in entries))
        self._next_id = max(self._next_id, max(e.entry_id for e in entries) + 1)


def _opt(value) -> Decimal | None:
    return None if value is None else Decimal(str(value)).quantize(Decimal("0.0001"))


def _price_of(entry: Entry, kind: str) -> Decimal | None:
    return entry.unit_price if kind in OUT_KINDS else entry.unit_cost
