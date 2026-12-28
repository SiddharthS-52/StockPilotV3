"""Purchase orders: draft, place, cancel, receive (plan step 1.8; V2 `create_order`/`change_order_status`).

Rules carried over from V2: a draft does not add stock; only a placed order counts as incoming;
one open draft per supplier; quantities are whole case packs; a supplier's minimum order must be
met before an order is marked placed (a manual attestation, the app does not transmit orders).
Statuses: Draft, Placed, Partially received, Received, Closed short, Cancelled.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Callable, Iterable, Mapping

import pandas as pd

from .receiving import PoLine, PurchaseOrder

DRAFT, PLACED, PARTIAL, RECEIVED, CLOSED_SHORT, CANCELLED = (
    "Draft", "Placed", "Partially received", "Received", "Closed short", "Cancelled")


class OrderError(ValueError):
    pass


@dataclass(frozen=True)
class OrderLine:
    sku: str
    qty_ordered: Decimal
    qty_received: Decimal
    unit_cost: Decimal
    case_pack: int


@dataclass(frozen=True)
class Order:
    order_id: str
    supplier_id: str
    created_on: date
    delivery_on: date
    status: str
    lines: tuple[OrderLine, ...]
    notes: str = "Owner approval required"

    @property
    def subtotal(self) -> Decimal:
        return sum((l.qty_ordered * l.unit_cost for l in self.lines), Decimal(0))


class OrderBook:
    def __init__(self, id_factory: Callable[[], str] | None = None) -> None:
        self._orders: dict[str, Order] = {}
        self._counter = 0
        self._id_factory = id_factory or self._sequential

    def _sequential(self) -> str:
        self._counter += 1
        return f"PO-{self._counter:04d}"

    def get(self, order_id: str) -> Order:
        try:
            return self._orders[order_id]
        except KeyError:
            raise OrderError("Order not found.") from None

    def orders(self) -> list[Order]:
        return list(self._orders.values())

    def create_draft(self, supplier_id: str, lines: Iterable[Mapping], delivery_on: date, created_on: date,
                     known_suppliers: Iterable[str]) -> Order:
        lines = list(lines)
        if not lines:
            raise OrderError("No recommended items for this supplier.")
        if supplier_id not in set(known_suppliers):
            raise OrderError("Unknown supplier.")
        if any(o.supplier_id == supplier_id and o.status == DRAFT for o in self._orders.values()):
            raise OrderError("A draft already exists for this supplier. Review it instead of creating a duplicate.")
        built = []
        for line in lines:
            qty = Decimal(str(line["order_units"]))
            if qty <= 0:
                continue
            pack = int(line["case_pack"])
            cost = Decimal(str(line["unit_cost"]))
            if pack < 1 or qty % pack:
                raise OrderError(f"{line['sku']}: order quantities must be whole case packs ({pack}).")
            if cost <= 0:
                raise OrderError("unit cost must be greater than zero.")
            built.append(OrderLine(str(line["sku"]), qty, Decimal(0), cost, pack))
        if not built:
            raise OrderError("Set at least one quantity above zero.")
        order = Order(self._id_factory(), supplier_id, created_on, delivery_on, DRAFT, tuple(built))
        self._orders[order.order_id] = order
        return order

    def place(self, order_id: str, supplier_minimum) -> Order:
        order = self.get(order_id)
        if order.status != DRAFT:
            raise OrderError("Only an unapproved draft can be placed or cancelled.")
        minimum = Decimal(str(supplier_minimum))
        if order.subtotal < minimum:
            raise OrderError(f"Supplier minimum not met: order {order.subtotal:,.2f}, minimum {minimum:,.2f}. "
                             "Keep this as a draft or change case quantities.")
        self._orders[order_id] = replace(order, status=PLACED)
        return self._orders[order_id]

    def cancel(self, order_id: str) -> Order:
        order = self.get(order_id)
        if order.status != DRAFT:
            raise OrderError("Only an unapproved draft can be placed or cancelled.")
        self._orders[order_id] = replace(order, status=CANCELLED)
        return self._orders[order_id]

    def open_orders(self, supplier_id: str) -> list[Order]:
        return [o for o in self._orders.values() if o.supplier_id == supplier_id and o.status in (PLACED, PARTIAL)]

    def to_receiving(self, order_id: str) -> PurchaseOrder:
        order = self.get(order_id)
        return PurchaseOrder(order.order_id, order.supplier_id, order.status,
                             tuple(PoLine(l.sku, l.qty_ordered, l.qty_received, l.unit_cost) for l in order.lines))

    def apply_receipt(self, after: PurchaseOrder) -> Order:
        """Store the order as `receiving.post_invoice` left it (received quantities and new status)."""
        order = self.get(after.order_id)
        received = {l.sku: l.qty_received for l in after.lines}
        lines = tuple(replace(l, qty_received=received[l.sku]) for l in order.lines)
        self._orders[order.order_id] = replace(order, status=after.status, lines=lines)
        return self._orders[order.order_id]

    def frames(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        orders = pd.DataFrame([{"order_id": o.order_id, "supplier_id": o.supplier_id, "created_date": o.created_on.isoformat(),
                                "delivery_date": o.delivery_on.isoformat(), "status": o.status, "notes": o.notes}
                               for o in self._orders.values()],
                              columns=["order_id", "supplier_id", "created_date", "delivery_date", "status", "notes"])
        lines = pd.DataFrame([{"order_id": o.order_id, "sku": l.sku, "qty_ordered": float(l.qty_ordered),
                               "qty_received": float(l.qty_received), "unit_cost": float(l.unit_cost), "case_pack": l.case_pack}
                              for o in self._orders.values() for l in o.lines],
                             columns=["order_id", "sku", "qty_ordered", "qty_received", "unit_cost", "case_pack"])
        return orders, lines
