"""Imported supplier invoices waiting for the owner's verification (plan step 1.8).

An imported invoice (from a CSV or PDF) is only a draft: nothing changes stock until the owner
confirms the received quantities (`receiving.post_invoice`). A supplier invoice number can be
imported once. Lines are matched to store SKUs through the saved supplier item codes; anything
unmatched stays flagged "Confirm mapping" for the owner.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Callable, Iterable, Mapping

import pandas as pd

from .invoice_text import ParsedLine


class InvoiceBookError(ValueError):
    pass


@dataclass(frozen=True)
class DraftLine:
    line_id: str
    line_no: int
    supplier_sku: str
    description: str
    sku: str | None
    qty_billed: Decimal
    qty_received: Decimal | None
    unit_cost: Decimal
    best_before: date | None
    match_note: str


@dataclass(frozen=True)
class StoredInvoice:
    invoice_id: str
    supplier_id: str
    invoice_no: str
    invoice_date: date
    source_name: str
    status: str                          # Pending | Posted | Cancelled
    order_id: str | None
    lines: tuple[DraftLine, ...]


class InvoiceBook:
    def __init__(self, id_factory: Callable[[], str] | None = None) -> None:
        self._invoices: dict[str, StoredInvoice] = {}
        self._counter = 0
        self._id_factory = id_factory or self._sequential

    def _sequential(self) -> str:
        self._counter += 1
        return f"INV-{self._counter:04d}"

    def get(self, invoice_id: str) -> StoredInvoice:
        try:
            return self._invoices[invoice_id]
        except KeyError:
            raise InvoiceBookError("Invoice not found.") from None

    def all(self) -> list[StoredInvoice]:
        return list(self._invoices.values())

    def pending(self) -> list[StoredInvoice]:
        return [i for i in self._invoices.values() if i.status == "Pending"]

    def add_pending(self, lines: Iterable[ParsedLine], *, supplier_id: str, invoice_no: str, invoice_date: date,
                    source_name: str, known_suppliers: Iterable[str], supplier_items: Mapping[tuple[str, str], str],
                    known_skus: Iterable[str]) -> StoredInvoice:
        invoice_no = str(invoice_no).strip()
        if supplier_id not in set(known_suppliers):
            raise InvoiceBookError(f"Unknown supplier {supplier_id}. Add the supplier first.")
        if any(i.supplier_id == supplier_id and i.invoice_no == invoice_no for i in self._invoices.values()):
            raise InvoiceBookError(f"Invoice {invoice_no} from {supplier_id} was already imported; no duplicate created.")
        known = set(known_skus)
        invoice_id = self._id_factory()
        drafts = []
        for n, line in enumerate(lines, start=1):
            mapped = supplier_items.get((supplier_id, line.supplier_sku))
            sku = line.sku if line.sku in known else (mapped or (line.supplier_sku if line.supplier_sku in known else None))
            drafts.append(DraftLine(f"{invoice_id}-L{n}", line.line_no or n, line.supplier_sku, line.description, sku,
                                    line.qty_billed, line.qty_received, line.unit_cost, line.best_before,
                                    "Saved supplier mapping" if mapped else "Confirm mapping"))
        if not drafts:
            raise InvoiceBookError("The invoice has no lines.")
        stored = StoredInvoice(invoice_id, supplier_id, invoice_no, invoice_date, source_name, "Pending", None, tuple(drafts))
        self._invoices[invoice_id] = stored
        return stored

    def mark_posted(self, invoice_id: str, order_id: str | None) -> StoredInvoice:
        invoice = self.get(invoice_id)
        if invoice.status != "Pending":
            raise InvoiceBookError("Invoice already posted or cancelled.")
        self._invoices[invoice_id] = replace(invoice, status="Posted", order_id=order_id)
        return self._invoices[invoice_id]

    def cancel(self, invoice_id: str) -> StoredInvoice:
        invoice = self.get(invoice_id)
        if invoice.status != "Pending":
            raise InvoiceBookError("Invoice already posted or cancelled.")
        self._invoices[invoice_id] = replace(invoice, status="Cancelled")
        return self._invoices[invoice_id]

    def frames(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        invoices = pd.DataFrame([{"invoice_id": i.invoice_id, "supplier_id": i.supplier_id, "invoice_no": i.invoice_no,
                                  "invoice_date": i.invoice_date.isoformat(), "source_name": i.source_name,
                                  "status": i.status, "order_id": i.order_id} for i in self._invoices.values()],
                                columns=["invoice_id", "supplier_id", "invoice_no", "invoice_date", "source_name", "status", "order_id"])
        lines = pd.DataFrame([{"line_id": l.line_id, "invoice_id": i.invoice_id, "line_no": l.line_no,
                               "supplier_sku": l.supplier_sku, "description": l.description, "sku": l.sku,
                               "qty_billed": float(l.qty_billed),
                               "qty_received": float(l.qty_received) if l.qty_received is not None else float("nan"),
                               "unit_cost": float(l.unit_cost), "best_before": l.best_before.isoformat() if l.best_before else None,
                               "match_note": l.match_note} for i in self._invoices.values() for l in i.lines],
                             columns=["line_id", "invoice_id", "line_no", "supplier_sku", "description", "sku",
                                      "qty_billed", "qty_received", "unit_cost", "best_before", "match_note"])
        return invoices, lines
