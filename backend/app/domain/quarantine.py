"""Records that must not touch stock until a person resolves them (plan step 1.8).

V2's "staged issues": sales for products the catalogue does not know, and impossible stock
readings (negative counts) from external files. Resolving an unknown sale posts it to the ledger
under the product the owner picks; excluding it records why nothing was posted; resolving a bad
count turns the verified physical count into an adjustment.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Iterable

import pandas as pd

from .ledger import Count, Ledger

UNKNOWN_SALE, IMPOSSIBLE_COUNT = "unidentified_sale", "impossible_count"


class QuarantineError(ValueError):
    pass


@dataclass(frozen=True)
class QuarantineItem:
    issue_id: str
    issue_type: str
    source_ref: str
    sku: str                           # '' for an unknown sale until it is matched
    day: date
    description: str
    reported_qty: Decimal | None = None
    unit_price: Decimal | None = None
    reported_onhand: Decimal | None = None
    status: str = "open"
    resolution: str = ""


class Quarantine:
    def __init__(self) -> None:
        self._items: dict[str, QuarantineItem] = {}

    @classmethod
    def from_items(cls, items: list[QuarantineItem]) -> "Quarantine":
        q = cls()
        q._items = {i.issue_id: i for i in items}
        return q

    def items(self) -> list[QuarantineItem]:
        return list(self._items.values())

    def open_items(self, issue_type: str | None = None) -> list[QuarantineItem]:
        return [i for i in self._items.values() if i.status == "open" and (issue_type is None or i.issue_type == issue_type)]

    def get(self, issue_id: str) -> QuarantineItem:
        try:
            return self._items[issue_id]
        except KeyError:
            raise QuarantineError("Issue not found.") from None

    def add_unknown_sale(self, day: date, code: str, units, unit_price) -> QuarantineItem:
        """A re-upload replaces the quantity of a still-open item instead of adding a duplicate."""
        issue_id = f"DQ-UPLOAD-{day.isoformat()}-{code}"
        existing = self._items.get(issue_id)
        if existing is not None and existing.status != "open":
            return existing
        item = QuarantineItem(issue_id, UNKNOWN_SALE, code, "", day, f"Unknown daily POS item {code}",
                              Decimal(str(units)), Decimal(str(unit_price)))
        self._items[issue_id] = item
        return item

    def add_impossible_count(self, issue_id: str, sku: str, day: date, reported_onhand, source_ref: str = "",
                             description: str = "Unusable negative on-hand count in an external file") -> QuarantineItem:
        item = QuarantineItem(issue_id, IMPOSSIBLE_COUNT, source_ref, sku, day, description,
                              reported_onhand=Decimal(str(reported_onhand)))
        self._items[issue_id] = item
        return item

    def load_rows(self, frame: pd.DataFrame) -> int:
        """Load pre-existing records (a demonstration or migrated set) keeping their ids."""
        count = 0
        for row in frame.to_dict("records"):
            issue_id, kind = str(row["issue_id"]), str(row["issue_type"])
            day = date.fromisoformat(str(row["date"])[:10])
            def number(key):
                value = row.get(key)
                return None if value is None or str(value).strip() in ("", "nan", "None") else Decimal(str(value))
            if kind == UNKNOWN_SALE:
                self._items[issue_id] = QuarantineItem(issue_id, kind, str(row.get("source_ref", "")), "", day,
                                                       str(row.get("description", "")), number("reported_qty"),
                                                       number("unit_price"), None, str(row.get("status", "open")))
            elif kind == IMPOSSIBLE_COUNT:
                self._items[issue_id] = QuarantineItem(issue_id, kind, str(row.get("source_ref", "")), str(row["sku"]), day,
                                                       str(row.get("description", "")), None, None, number("reported_onhand"),
                                                       str(row.get("status", "open")))
            else:
                raise QuarantineError(f"unknown issue type {kind!r}")
            count += 1
        return count

    def _open(self, issue_id: str) -> QuarantineItem:
        item = self.get(issue_id)
        if item.status != "open":
            raise QuarantineError("Issue no longer open.")
        return item

    def _close(self, item: QuarantineItem, resolution: str) -> str:
        self._items[item.issue_id] = replace(item, status="resolved", resolution=resolution)
        return resolution

    def resolve_unknown_sale(self, issue_id: str, sku: str, ledger: Ledger, known_skus: Iterable[str]) -> str:
        item = self._open(issue_id)
        if item.issue_type != UNKNOWN_SALE:
            raise QuarantineError("Use an available resolution for this issue.")
        if sku not in set(known_skus):
            raise QuarantineError("Select an existing product to match the unidentified sale.")
        ledger.post(sku, item.day, "sale", item.reported_qty, source_type="resolved_pos", unit_price=item.unit_price,
                    source_ref=issue_id, note=f"Matched {item.source_ref}")
        return self._close(item, f"Matched POS code {item.source_ref} to {sku}; posted sale.")

    def exclude(self, issue_id: str) -> str:
        item = self._open(issue_id)
        return self._close(item, "Excluded from calculations after manual review; no stock movement posted.")

    def resolve_count(self, issue_id: str, verified_count, ledger: Ledger, on: date) -> Count:
        item = self._open(issue_id)
        if item.issue_type != IMPOSSIBLE_COUNT:
            raise QuarantineError("Use an available resolution for this issue.")
        if verified_count is None:
            raise QuarantineError("Enter the verified nonnegative count.")
        count = ledger.record_count(item.sku, on, verified_count)
        adjustment = count.counted - count.expected
        self._close(item, f"Counted {count.counted} units; adjustment {adjustment:+}")
        return count

    def to_frame(self) -> pd.DataFrame:
        cols = ["issue_id", "issue_type", "source_ref", "sku", "date", "description", "reported_qty", "unit_price",
                "reported_onhand", "status", "resolution"]
        return pd.DataFrame([{"issue_id": i.issue_id, "issue_type": i.issue_type, "source_ref": i.source_ref, "sku": i.sku,
                              "date": i.day.isoformat(), "description": i.description,
                              "reported_qty": float(i.reported_qty) if i.reported_qty is not None else float("nan"),
                              "unit_price": float(i.unit_price) if i.unit_price is not None else float("nan"),
                              "reported_onhand": float(i.reported_onhand) if i.reported_onhand is not None else float("nan"),
                              "status": i.status, "resolution": i.resolution} for i in self._items.values()], columns=cols)
