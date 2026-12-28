"""Expiry lots for short-life stock (audit fix #3, plan step 1.4).

V2 created lots only for the opening import and for posted invoices (`store.py:319, 561`).
Stock received through the daily receipts CSV never got a lot, so it was invisible to expiry,
markdown and waste-risk logic.

Rule in V3: **a receipt of a short-life SKU never enters stock untracked.**
* With a best-before date -> a dated lot.
* Invoice / manual receiving (a person is looking at the delivery): the date is REQUIRED; without
  it nothing is posted.
* Bulk daily CSV without a date: the stock is posted (it did arrive) with an UNDATED lot, which
  raises a visible exception until someone enters the date. Never silently untracked.
* Categories that do not track dates get no lots (as in V2: no extra work for cans).

Lots are not ledger entries (the ledger holds quantities); a lot records what a receipt contained.
Changes to lots are kept as events, and a superseded lot is voided, never deleted.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

import pandas as pd

from .cost_history import CostBook
from .ledger import Entry, Ledger

FRAME_COLUMNS = ["lot_id", "sku", "received_date", "best_before", "starting_units", "source_ref"]


class LotError(ValueError):
    pass


@dataclass(frozen=True)
class Lot:
    lot_id: str
    sku: str
    received_on: date
    best_before: date | None          # None = undated: needs a date entered
    units: Decimal                    # quantity this lot started with
    unit_cost: Decimal | None
    source_type: str                  # invoice | receipt_import | manual | opening
    source_ref: str | None
    receipt_entry_id: int | None      # the ledger entry that brought this stock in
    status: str = "active"            # active | voided


class LotBook:
    def __init__(self) -> None:
        self._lots: dict[str, Lot] = {}
        self._events: list[tuple[str, str, str]] = []     # (lot_id, event, detail)

    @classmethod
    def from_lots(cls, lots: list[Lot]) -> "LotBook":
        """Restore stored lots. Events are only those recorded after loading, so a repository writes just the new ones."""
        book = cls()
        book._lots = {l.lot_id: l for l in lots}
        return book

    @property
    def events(self) -> tuple[tuple[str, str, str], ...]:
        return tuple(self._events)

    def add(self, lot: Lot) -> Lot:
        if lot.lot_id in self._lots:
            raise LotError(f"lot {lot.lot_id} already exists")
        if lot.best_before is not None and lot.best_before < lot.received_on:
            raise LotError(f"{lot.sku}: best-before {lot.best_before} predates receipt {lot.received_on}; hold for review")
        self._lots[lot.lot_id] = lot
        self._events.append((lot.lot_id, "created", "undated" if lot.best_before is None else f"best_before={lot.best_before}"))
        return lot

    def get(self, lot_id: str) -> Lot:
        return self._lots[lot_id]

    def lots(self, sku: str | None = None, *, include_voided: bool = False) -> list[Lot]:
        return [l for l in self._lots.values()
                if (sku is None or l.sku == sku) and (include_voided or l.status == "active")]

    def undated(self) -> list[Lot]:
        return [l for l in self.lots() if l.best_before is None]

    def live_for_entry(self, entry_id: int) -> list[Lot]:
        return [l for l in self.lots() if l.receipt_entry_id == entry_id]

    def date_lot(self, lot_id: str, best_before: date, *, by: str = "") -> Lot:
        lot = self._lots[lot_id]
        if lot.status != "active":
            raise LotError("a voided lot cannot be changed")
        if best_before < lot.received_on:
            raise LotError(f"{lot.sku}: best-before {best_before} predates receipt {lot.received_on}; hold for review")
        updated = replace(lot, best_before=best_before)
        self._lots[lot_id] = updated
        self._events.append((lot_id, "dated", f"{lot.best_before} -> {best_before} by {by or 'unknown'}"))
        return updated

    def void(self, lot_id: str, reason: str) -> None:
        lot = self._lots[lot_id]
        if lot.status == "voided":
            return
        self._lots[lot_id] = replace(lot, status="voided")
        self._events.append((lot_id, "voided", reason))

    def void_for_entry(self, entry_id: int, reason: str) -> None:
        for lot in self.live_for_entry(entry_id):
            self.void(lot.lot_id, reason)

    def to_frame(self) -> pd.DataFrame:
        """Dated, active lots in the shape the engine's expiry logic reads (`store['lots']`)."""
        rows = [{"lot_id": l.lot_id, "sku": l.sku, "received_date": l.received_on.isoformat(),
                 "best_before": l.best_before.isoformat(),
                 "starting_units": float(l.units),
                 "source_ref": l.source_ref or ""}
                for l in self.lots() if l.best_before is not None]
        return pd.DataFrame(rows, columns=FRAME_COLUMNS)

    def exceptions(self) -> list[dict]:
        """Open data-quality issues for stock that is received but has no expiry date."""
        return [{"issue_id": f"undated_lot:{l.lot_id}", "kind": "undated_lot", "sku": l.sku,
                 "description": f"{l.units} units of {l.sku} received {l.received_on} have no best-before date",
                 "impact": round(float(l.units * (l.unit_cost or 0)), 2), "action": "Enter best-before"}
                for l in self.undated()]


def check_receipt_date(sku: str, received_on: date, best_before: date | None, *, tracks_dates: bool,
                       require_date: bool) -> None:
    """Raise LotError if a receipt of this SKU may not be posted as given."""
    if not tracks_dates:
        return
    if best_before is None:
        if require_date:
            raise LotError(f"{sku}: enter a best-before date for short-life stock")
        return
    if best_before < received_on:
        raise LotError(f"{sku}: best-before {best_before} predates receipt {received_on}; hold for review")


def record_receipt(ledger: Ledger, lots: LotBook, *, sku: str, on: date, units, source_type: str,
                   source_ref: str | None = None, unit_cost=None, best_before: date | None = None,
                   tracks_dates: bool, require_date: bool = True, batch_id: str | None = None,
                   note: str = "") -> tuple[Entry, Lot | None]:
    """Post one receipt to the ledger and create its lot, or do neither."""
    check_receipt_date(sku, on, best_before, tracks_dates=tracks_dates, require_date=require_date)
    entry = ledger.post(sku, on, "receipt", units, source_type=source_type, unit_cost=unit_cost,
                        batch_id=batch_id, note=note, source_ref=source_ref)
    if not tracks_dates:
        return entry, None
    lot = lots.add(Lot(f"LOT-E{entry.entry_id}", sku, on, best_before, entry.delta,
                       entry.unit_cost, source_type, source_ref, entry.entry_id))
    return entry, lot


def reverse_receipt(ledger: Ledger, lots: LotBook, entry_id: int, *, reason: str,
                    costs: CostBook | None = None, actor: str = "") -> Entry:
    """Undo a receipt (ledger reversal), void its lots and revert the cost changes it caused."""
    if costs is not None and not actor.strip():
        raise ValueError("an actor is required when product costs are reverted")
    reversal = ledger.reverse(entry_id, reason=reason)
    lots.void_for_entry(entry_id, f"receipt reversed: {reason}")
    if costs is not None:
        costs.revert_for_entry(entry_id, actor=actor, reason=f"receipt reversed: {reason}")
    return reversal
