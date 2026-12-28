"""Regular selling price changes (plan step 1.8; V2 `set_price`).

A price change is an event in the price history, never a stock movement. The regular price may
not be set below the verified cost (clearance markdowns follow their own path). Approval by a
second person is recorded when given and enforced once the approval workflow exists (Phase 3).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

from .cost_history import CostBook, PriceBook, ValueEvent


class PricingError(ValueError):
    pass


def set_regular_price(prices: PriceBook, costs: CostBook, sku: str, new_price, *, on: date, actor: str,
                      note: str = "", approved_by: str | None = None) -> ValueEvent | None:
    try:
        price = Decimal(str(new_price))
    except InvalidOperation:
        raise PricingError("new selling price must be a number.") from None
    if not price.is_finite() or price <= 0:
        raise PricingError("new selling price must be greater than zero.")
    cost = costs.as_of(sku, on)
    if cost is not None and price < cost:
        raise PricingError("Regular retail price cannot be below verified unit cost. Review the margin guardrail "
                           "or use a separately approved markdown.")
    return prices.set(sku, price, effective_on=on, source_type="manual", actor=actor, note=note or "Owner-approved regular price change",
                      approved_by=approved_by)
