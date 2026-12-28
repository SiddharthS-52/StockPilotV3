"""Reduced-price label preparation (plan step 1.8; V2 `prepare_markdown`).

Preparing a label is a record only: it does not change the regular price or the stock. The owner
updates the POS price by hand; confirmed disposals go through `dispositions.py`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable

from .lots import LotBook


class MarkdownError(ValueError):
    pass


@dataclass(frozen=True)
class MarkdownLabel:
    markdown_id: str
    day: date
    sku: str
    lot_id: str | None
    old_price: Decimal
    new_price: Decimal
    qty_eligible: Decimal
    status: str = "Label prepared"
    note: str = "Update your POS selling price before applying labels."


class MarkdownBook:
    def __init__(self, id_factory: Callable[[], str] | None = None) -> None:
        self._labels: list[MarkdownLabel] = []
        self._id_factory = id_factory or (lambda: f"MARK-{len(self._labels) + 1:04d}")

    @property
    def labels(self) -> tuple[MarkdownLabel, ...]:
        return tuple(self._labels)

    def prepare(self, *, sku: str, lot_id: str | None, discount, qty, on: date, current_price, max_markdown_pct,
                lots: LotBook) -> MarkdownLabel:
        discount = Decimal(str(discount))
        if not Decimal(0) < discount < Decimal(1):
            raise MarkdownError("Discount must be between 0 and 100%.")
        quantity = Decimal(str(qty))
        if quantity <= 0:
            raise MarkdownError("markdown units must be greater than zero.")
        if lot_id:
            try:
                lot = lots.get(lot_id)
            except KeyError:
                raise MarkdownError("Lot not found.") from None
            if lot.sku != sku:
                raise MarkdownError("Lot not found.")
        if discount > Decimal(str(max_markdown_pct)) + Decimal("0.000000001"):
            raise MarkdownError("Discount exceeds this category maximum. Update the policy before preparing labels.")
        old = Decimal(str(current_price))
        new = (old * (1 - discount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        label = MarkdownLabel(self._id_factory(), on, sku, lot_id or None, old, new, quantity)
        self._labels.append(label)
        return label
