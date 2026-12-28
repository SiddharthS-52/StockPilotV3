"""Append-only history of a product's unit cost (and, with the same rules, its selling price).

Audit fix #4 (plan step 1.5). V2 overwrote `products.unit_cost_cad` in three places
(`store.py:444` daily receipts, `:558` invoices, `:658` manual fix) and recorded nothing: not the
old value, the source, or who did it. Here the product's current cost is DERIVED from events:

* Every change is an event: SKU, old value, new value, effective date, source, who, and a
  link to the receipt that caused it.
* Events are never edited or deleted. Undoing one appends a reverting event.
* The cost in force on a day is the event with the latest (effective date, recording order), so
  a late-entered older invoice fixes history without overwriting a newer cost.
* A "change" to the value already in force is not an event, so re-uploading a file is silent.
* The `actor` is mandatory. Manual changes should also carry `approved_by` once the approval
  workflow exists (blueprint: changing cost or price needs approval); recorded now, enforced later.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping

SOURCE_TYPES = ("opening", "invoice", "receipt_import", "manual", "migration", "revert")


class HistoryError(ValueError):
    pass


@dataclass(frozen=True)
class ValueEvent:
    event_id: int
    seq: int
    attribute: str                    # unit_cost | unit_price
    sku: str
    effective_on: date
    old_value: Decimal | None         # what was in force on that date before this event
    new_value: Decimal | None         # None only for a revert to "no cost recorded"
    source_type: str
    source_ref: str | None            # invoice line id, batch id, ticket...
    ledger_entry_id: int | None       # the receipt entry that caused it, if any
    actor: str
    note: str = ""
    approved_by: str | None = None
    reverts: int | None = None


def _money(value, what: str) -> Decimal:
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise HistoryError(f"{what} must be a number, got {value!r}") from None
    if not d.is_finite() or d <= 0:
        raise HistoryError(f"{what} must be greater than zero, got {value!r}")
    if d != d.quantize(Decimal("0.0001")):
        raise HistoryError(f"{what} has more than 4 decimal places: {value!r}")
    return d.quantize(Decimal("0.0001"))


class ValueHistory:
    attribute = "unit_cost"

    def __init__(self) -> None:
        self._events: list[ValueEvent] = []
        self._seq = 0
        self._next_id = 0

    @classmethod
    def from_events(cls, events: list[ValueEvent]):
        """Restore stored events (their ids and recording order are kept)."""
        book = cls()
        book._events = sorted(events, key=lambda e: e.seq)
        book._seq = max([e.seq for e in events], default=0)
        book._next_id = max([e.event_id for e in events], default=-1) + 1
        return book

    # ------------------------------------------------------------------ reads
    @property
    def events(self) -> tuple[ValueEvent, ...]:
        return tuple(self._events)

    def history(self, sku: str) -> list[ValueEvent]:
        return [e for e in self._events if e.sku == sku]

    def _winner(self, sku: str, day: date | None) -> ValueEvent | None:
        pool = [e for e in self._events if e.sku == sku and (day is None or e.effective_on <= day)]
        return max(pool, key=lambda e: (e.effective_on, e.seq)) if pool else None

    def as_of(self, sku: str, day: date) -> Decimal | None:
        winner = self._winner(sku, day)
        return winner.new_value if winner else None

    def current(self, sku: str) -> Decimal | None:
        winner = self._winner(sku, None)
        return winner.new_value if winner else None

    def current_values(self) -> dict[str, Decimal]:
        skus = {e.sku for e in self._events}
        return {s: v for s in sorted(skus) if (v := self.current(s)) is not None}

    def missing(self, skus: Iterable[str]) -> list[str]:
        return [s for s in skus if self.current(s) is None]

    def reverted_ids(self) -> set[int]:
        return {e.reverts for e in self._events if e.reverts is not None}

    # ------------------------------------------------------------------ writes
    def set(self, sku: str, new_value, *, effective_on: date, source_type: str, actor: str,
            source_ref: str | None = None, ledger_entry_id: int | None = None, note: str = "",
            approved_by: str | None = None) -> ValueEvent | None:
        """Record a change. Returns None when the value in force on that day is already `new_value`."""
        sku = str(sku).strip()
        if not sku:
            raise HistoryError("sku is required")
        if not str(actor or "").strip():
            raise HistoryError("actor is required: every change must say who made it")
        if source_type not in SOURCE_TYPES or source_type == "revert":
            raise HistoryError(f"unknown source_type {source_type!r}")
        value = _money(new_value, self.attribute)
        before = self.as_of(sku, effective_on)
        if before == value:
            return None
        return self._append(sku, effective_on, before, value, source_type, source_ref, ledger_entry_id,
                            actor.strip(), note, approved_by, None)

    def seed(self, values: Mapping[str, object], *, on: date, actor: str, source_type: str = "opening") -> int:
        """Record starting values (catalogue import or migration). Returns the number of events."""
        count = 0
        for sku, value in values.items():
            if value is None:
                continue
            count += self.set(sku, value, effective_on=on, source_type=source_type, actor=actor,
                              note="starting value") is not None
        return count

    def revert(self, event_id: int, *, actor: str, reason: str) -> ValueEvent | None:
        """Undo an event by appending a reverting event. A no-op if the event no longer decides any day."""
        original = next((e for e in self._events if e.event_id == event_id), None)
        if original is None:
            raise HistoryError("unknown event")
        if original.reverts is not None:
            raise HistoryError("a reverting event cannot itself be reverted; record a new change instead")
        if event_id in self.reverted_ids():
            raise HistoryError("event is already reverted")
        if not str(actor or "").strip() or not str(reason or "").strip():
            raise HistoryError("actor and reason are required")
        if self._winner(original.sku, original.effective_on) is not original:
            return None            # another event for the same day came later: nothing to undo
        return self._append(original.sku, original.effective_on, original.new_value, original.old_value,
                            "revert", original.source_ref, original.ledger_entry_id, actor.strip(), reason,
                            None, event_id)

    def revert_for_entry(self, ledger_entry_id: int, *, actor: str, reason: str) -> list[ValueEvent]:
        """Undo the changes caused by a receipt that is being reversed."""
        out = []
        for e in sorted(self._events, key=lambda e: e.seq, reverse=True):
            if (e.ledger_entry_id == ledger_entry_id and e.reverts is None and e.event_id not in self.reverted_ids()):
                reverting = self.revert(e.event_id, actor=actor, reason=reason)
                if reverting is not None:
                    out.append(reverting)
        return out

    def _append(self, sku, effective_on, old, new, source_type, source_ref, entry_id, actor, note, approved_by,
                reverts) -> ValueEvent:
        self._seq += 1
        event = ValueEvent(self._next_id, self._seq, self.attribute, sku, effective_on, old, new, source_type,
                           source_ref, entry_id, actor, note, approved_by, reverts)
        self._events.append(event)
        self._next_id += 1
        return event


class CostBook(ValueHistory):
    attribute = "unit_cost"


class PriceBook(ValueHistory):
    """Selling price history, same rules. The 'never below cost' guard and approvals come with pricing."""
    attribute = "unit_price"
