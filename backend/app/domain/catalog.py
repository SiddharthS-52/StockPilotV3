"""Catalogue rules: products, suppliers, supplier item codes, category policies (plan step 1.8).

Ports V2's validations from `store.py` (`set_policy`, `set_supplier`, `add_supplier`,
`set_supplier_item`, `update_barcode`) as pure rules with V2's messages. Selling price and cost
live in their own histories (`cost_history.py`); the values held here are the starting ones.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping

import pandas as pd

SUPPLIER_TYPES = ("Wholesale", "DSD", "Cash & Carry")


class CatalogError(ValueError):
    pass


def _int(value, name: str, *, minimum: int = 0) -> int:
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number != number.to_integral_value():
            raise ValueError
    except (InvalidOperation, ValueError):
        raise CatalogError(f"{name} must be a whole number; got {value!r}.") from None
    if int(number) < minimum:
        raise CatalogError(f"{name} cannot be less than {minimum}: {int(number)}")
    return int(number)


def parse_weekdays(value, name: str) -> str:
    """'0,3' -> '0,3'. Weekdays are 0 (Monday) to 6 (Sunday)."""
    try:
        days = [int(v) for v in str(value).split(",") if v.strip()]
    except ValueError:
        raise CatalogError(f"{name}: weekdays must be integers 0-6.") from None
    if not days or any(d < 0 or d > 6 for d in days):
        raise CatalogError(f"{name}: use comma-separated weekdays 0 (Mon) through 6 (Sun).")
    return ",".join(str(d) for d in days)


def parse_cutoff(value) -> str:
    text = str(value)
    try:
        hh, mm = text.split(":")
        if len(text) != 5 or not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
            raise ValueError
    except ValueError:
        raise CatalogError("Cutoff must be HH:MM (24-hour time).") from None
    return text


@dataclass(frozen=True)
class Product:
    sku: str
    item_name: str
    category: str
    barcode: str = ""
    unit: str = "each"
    unit_price: Decimal = Decimal("0")
    unit_cost: Decimal | None = None
    price_sensitive: int = 0
    tax_class: str = "Review GST/HST"


@dataclass(frozen=True)
class Policy:
    category: str
    low_days: int
    target_days: int
    high_days: int
    lead_days: int
    target_margin: float
    track_dates: int
    silent_zero_days: int
    max_markdown_pct: float


@dataclass(frozen=True)
class Supplier:
    supplier_id: str
    supplier_name: str
    supplier_type: str
    order_weekdays: str
    delivery_weekdays: str
    order_cutoff: str
    minimum_order: Decimal
    lead_days: int


@dataclass(frozen=True)
class SupplierItem:
    supplier_id: str
    supplier_sku: str
    sku: str
    case_pack: int
    last_case_cost: Decimal | None
    preferred: int


def validate_policy(category: str, values: Mapping) -> Policy:
    low, target = _int(values["low_days"], "low days"), _int(values["target_days"], "target days")
    high, lead = _int(values["high_days"], "high days"), _int(values["lead_days"], "lead days")
    if not 0 < low < target < high or lead > 21 or high > 180:
        raise CatalogError("Set low < target < high, and lead time from 0 to 21 days.")
    margin = float(values["target_margin"])
    if not 0.05 <= margin <= 0.80:
        raise CatalogError("Target margin must be 5% to 80%.")
    markdown = float(values["max_markdown_pct"])
    if not 0 <= markdown <= 0.80:
        raise CatalogError("Maximum markdown must be 0% to 80%.")
    track = _int(values["track_dates"], "track dates")
    if track not in (0, 1):
        raise CatalogError("track_dates must be 0 or 1.")
    return Policy(category, low, target, high, lead, margin, track,
                  _int(values["silent_zero_days"], "zero-sales days", minimum=1), markdown)


def validate_supplier(supplier_id: str, name: str, supplier_type: str, order_days, delivery_days, cutoff,
                      minimum, lead) -> Supplier:
    supplier_id, name = str(supplier_id).strip(), str(name).strip()
    if not supplier_id or not name:
        raise CatalogError("Supplier ID and name cannot be empty.")
    if supplier_type not in SUPPLIER_TYPES:
        raise CatalogError("Select Wholesale, DSD or Cash & Carry.")
    lead_days = _int(lead, "lead days")
    try:
        minimum_order = Decimal(str(minimum))
    except InvalidOperation:
        raise CatalogError("Minimum order must be a number.") from None
    if not minimum_order.is_finite() or minimum_order < 0:
        raise CatalogError("Minimum order must be nonnegative.")
    if lead_days > 21:
        raise CatalogError("Lead time must be 0 to 21 days.")
    return Supplier(supplier_id, name, supplier_type, parse_weekdays(order_days, "order_weekdays"),
                    parse_weekdays(delivery_days, "delivery_weekdays"), parse_cutoff(cutoff), minimum_order, lead_days)


class Catalog:
    def __init__(self) -> None:
        self.products: dict[str, Product] = {}
        self.suppliers: dict[str, Supplier] = {}
        self.supplier_items: list[SupplierItem] = []
        self.policies: dict[str, Policy] = {}

    # ---------------------------------------------------------------- products
    def add_product(self, product: Product) -> None:
        if product.sku in self.products:
            raise CatalogError("Product list contains duplicate SKUs.")
        if product.unit_price <= 0:
            raise CatalogError(f"{product.sku}: unit price must be greater than zero.")
        self.products[product.sku] = product

    def set_barcode(self, sku: str, barcode: str) -> None:
        barcode = str(barcode).strip()
        if sku not in self.products:
            raise CatalogError("Unknown product.")
        if len(barcode) < 6:
            raise CatalogError("Enter a barcode with at least 6 characters.")
        if any(p.barcode == barcode and p.sku != sku for p in self.products.values()):
            raise CatalogError("This barcode is assigned to another item. Choose the correct value.")
        self.products[sku] = replace(self.products[sku], barcode=barcode)

    # ---------------------------------------------------------------- policies and suppliers
    def set_policy(self, category: str, values: Mapping) -> Policy:
        if category not in self.policies:
            raise CatalogError("Unknown category.")
        self.policies[category] = validate_policy(category, values)
        return self.policies[category]

    def add_supplier(self, *args) -> Supplier:
        supplier = validate_supplier(*args)
        if supplier.supplier_id in self.suppliers:
            raise CatalogError("Supplier ID is already in use.")
        self.suppliers[supplier.supplier_id] = supplier
        return supplier

    def set_supplier(self, supplier_id: str, changes: Mapping) -> Supplier:
        if supplier_id not in self.suppliers:
            raise CatalogError("Unknown supplier.")
        current = self.suppliers[supplier_id]
        updated = validate_supplier(supplier_id, current.supplier_name, current.supplier_type, changes["order_weekdays"],
                                    changes["delivery_weekdays"], changes["order_cutoff"], changes["minimum_order"],
                                    changes["lead_days"])
        self.suppliers[supplier_id] = updated
        return updated

    def assign_supplier_item(self, sku: str, supplier_id: str, supplier_sku: str, case_pack, *,
                             unit_cost: Decimal | None = None) -> SupplierItem:
        """Make `supplier_id` the preferred source of `sku` (V2 `set_supplier_item`). No stock moves."""
        pack = _int(case_pack, "case pack")
        if pack < 1:
            raise CatalogError("Case pack must be at least 1 unit.")
        supplier_sku = str(supplier_sku).strip()
        if not supplier_sku:
            raise CatalogError("Enter the supplier item code from an invoice or catalog.")
        if sku not in self.products:
            raise CatalogError("Unknown product.")
        if supplier_id not in self.suppliers:
            raise CatalogError("Unknown supplier.")
        for item in self.supplier_items:
            if item.supplier_id == supplier_id and item.supplier_sku == supplier_sku and item.sku != sku:
                raise CatalogError(f"Code {supplier_sku} is already assigned to {item.sku}.")
        cost = unit_cost if unit_cost is not None else self.products[sku].unit_cost
        case_cost = (cost * pack).quantize(Decimal("0.01")) if cost is not None else None
        self.supplier_items = [replace(i, preferred=0) if i.sku == sku else i for i in self.supplier_items
                               if not (i.supplier_id == supplier_id and i.supplier_sku == supplier_sku)]
        item = SupplierItem(supplier_id, supplier_sku, sku, pack, case_cost, 1)
        self.supplier_items.append(item)
        return item

    def supplier_item_map(self) -> dict[tuple[str, str], str]:
        return {(i.supplier_id, i.supplier_sku): i.sku for i in self.supplier_items}

    # ---------------------------------------------------------------- frames for the engine
    def products_frame(self, costs: Mapping[str, Decimal] | None = None, prices: Mapping[str, Decimal] | None = None) -> pd.DataFrame:
        rows = []
        for p in self.products.values():
            cost = (costs or {}).get(p.sku, p.unit_cost)
            price = (prices or {}).get(p.sku, p.unit_price)
            rows.append({"sku": p.sku, "item_name": p.item_name, "category": p.category, "barcode": p.barcode,
                         "unit": p.unit, "unit_price": float(price), "unit_cost": float(cost) if cost is not None else float("nan"),
                         "price_sensitive": p.price_sensitive, "tax_class": p.tax_class})
        return pd.DataFrame(rows, columns=["sku", "item_name", "category", "barcode", "unit", "unit_price", "unit_cost",
                                           "price_sensitive", "tax_class"])

    def suppliers_frame(self) -> pd.DataFrame:
        cols = ["supplier_id", "supplier_name", "supplier_type", "order_weekdays", "delivery_weekdays", "order_cutoff",
                "minimum_order", "lead_days"]
        return pd.DataFrame([{**{c: getattr(s, c) for c in cols}, "minimum_order": float(s.minimum_order)}
                             for s in self.suppliers.values()], columns=cols)

    def supplier_items_frame(self) -> pd.DataFrame:
        cols = ["supplier_id", "supplier_sku", "sku", "case_pack", "last_case_cost", "preferred"]
        return pd.DataFrame([{**{c: getattr(i, c) for c in cols},
                              "last_case_cost": float(i.last_case_cost) if i.last_case_cost is not None else float("nan")}
                             for i in self.supplier_items], columns=cols)

    def policies_frame(self) -> pd.DataFrame:
        cols = ["category", "low_days", "target_days", "high_days", "lead_days", "target_margin", "track_dates",
                "silent_zero_days", "max_markdown_pct"]
        return pd.DataFrame([{c: getattr(p, c) for c in cols} for p in self.policies.values()], columns=cols)

    def tracks_dates(self) -> dict[str, bool]:
        """SKU -> does its category ask for best-before dates (input to lots and receiving)."""
        return {p.sku: bool(self.policies[p.category].track_dates) for p in self.products.values()}
