"""Confirmed waste, donations and surplus sales (plan step 1.8; V2 `dispose_stock`).

Stock only changes when the owner confirms units have physically left. A disposal can name the
lot it came from; that explicit link takes precedence over the first-expiring-first-out estimate.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from .ledger import Entry, Ledger
from .lots import LotBook

KINDS = ("waste", "donation", "surplus_sale")


class DispositionError(ValueError):
    pass


def dispose(ledger: Ledger, lots: LotBook, *, sku: str, units, kind: str, on: date, unit_price=None,
            lot_id: str | None = None, note: str = "") -> Entry:
    if kind not in KINDS:
        raise DispositionError("Choose waste, donation or surplus sale.")
    quantity = Decimal(str(units))
    if quantity <= 0:
        raise DispositionError("Enter a quantity greater than zero.")
    if kind == "surplus_sale":
        if unit_price is None or Decimal(str(unit_price)) <= 0:
            raise DispositionError("recovered selling price must be greater than zero.")
    if lot_id:
        try:
            lot = lots.get(lot_id)
        except KeyError:
            raise DispositionError("That lot does not belong to this product.") from None
        if lot.sku != sku or lot.status != "active":
            raise DispositionError("That lot does not belong to this product.")
        if lot.received_on > on:
            raise DispositionError("Cannot remove stock before the lot was received.")
    return ledger.post(sku, on, kind, quantity, source_type="disposition", unit_price=unit_price if kind == "surplus_sale" else None,
                       lot_id=lot_id, note=note or "Owner-confirmed units" + (f" from lot {lot_id}" if lot_id else ""))
