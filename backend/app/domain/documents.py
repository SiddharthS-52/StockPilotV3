"""Printable documents: purchase orders, reduced-price labels, a sample invoice (plan step 1.8).

Ported from V2's `documents.py` (reportlab, BSD). Money is formatted in the store's currency
(decision D9), never a hard-coded `CA$`. Pure functions: bytes out, nothing written anywhere.
"""
from __future__ import annotations

import io
from typing import Iterable, Mapping

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen.canvas import Canvas

from .currency import format_money
from .markdowns import MarkdownLabel
from .purchase_orders import Order


def _canvas() -> tuple[io.BytesIO, Canvas]:
    buffer = io.BytesIO()
    return buffer, Canvas(buffer, pagesize=letter)


def purchase_order_pdf(order: Order, *, supplier_name: str, store_name: str, currency: str,
                       item_names: Mapping[str, str] | None = None) -> bytes:
    names = item_names or {}
    buffer, c = _canvas()
    c.setTitle(f"StockPilot {order.order_id}")
    c.setFillColor(HexColor("#17463e"))
    c.setFont("Helvetica-Bold", 20)
    c.drawString(42, 740, "PURCHASE ORDER")
    c.setFillColor(HexColor("#0f172a"))
    c.setFont("Helvetica", 10)
    c.drawString(42, 711, store_name)
    c.drawString(42, 690, f"To: {supplier_name}")
    c.drawString(42, 671, f"PO: {order.order_id}    Status: {order.status}")
    c.drawString(42, 653, f"Prepared: {order.created_on.isoformat()}    Delivery: {order.delivery_on.isoformat()}")
    c.setFont("Helvetica-Bold", 10)
    c.drawString(42, 622, "SKU")
    c.drawString(125, 622, "Product")
    c.drawRightString(420, 622, "Qty")
    c.drawRightString(490, 622, f"Unit ({currency})")
    c.drawRightString(565, 622, "Total")
    c.line(42, 617, 568, 617)
    y = 597
    for line in order.lines:
        if y < 80:
            c.showPage()
            y = 750
        c.setFont("Helvetica", 9)
        c.drawString(42, y, line.sku[:15])
        c.drawString(125, y, str(names.get(line.sku, line.sku))[:38])
        c.drawRightString(420, y, f"{line.qty_ordered:f}".rstrip("0").rstrip("."))
        c.drawRightString(490, y, f"{line.unit_cost:.2f}")
        c.drawRightString(565, y, f"{line.qty_ordered * line.unit_cost:.2f}")
        y -= 23
    c.line(42, y - 5, 568, y - 5)
    c.setFont("Helvetica-Bold", 12)
    c.drawRightString(565, y - 25, f"Total: {format_money(order.subtotal, currency)}")
    c.setFont("Helvetica", 9)
    c.drawString(42, y - 51, "Items are ordered, not received. Do not increase stock until goods are verified.")
    c.save()
    return buffer.getvalue()


def label_pdf(labels: Iterable[MarkdownLabel], *, store_name: str, currency: str,
              item_names: Mapping[str, str] | None = None) -> bytes:
    """Two-column sheet of reduced-price labels with an explicit 'POS price must match' line."""
    names = item_names or {}
    buffer, c = _canvas()
    c.setTitle("StockPilot Reduced Price Labels")
    c.setFont("Helvetica-Bold", 15)
    c.drawString(35, 750, "STOCKPILOT - REDUCED PRICE LABELS")
    c.setFont("Helvetica", 9)
    c.drawString(35, 733, store_name)
    c.setFillColor(HexColor("#9a3412"))
    c.drawString(35, 714, "IMPORTANT: Confirm matching price in your POS before applying labels.")
    c.setFillColor(HexColor("#0f172a"))
    per_page = 12
    for n, label in enumerate(labels):
        if n > 0 and n % per_page == 0:
            c.showPage()
        i = n % per_page
        x = 35 + (i % 2) * 279
        y = 677 - (i // 2) * 100
        c.setStrokeColor(HexColor("#d1d5db"))
        c.roundRect(x, y - 83, 265, 91, 7, stroke=1, fill=0)
        c.setFillColor(HexColor("#0e463e"))
        c.setFont("Helvetica-Bold", 10)
        c.drawString(x + 12, y - 9, str(names.get(label.sku, label.sku))[:35])
        c.setFont("Helvetica", 8)
        c.drawString(x + 12, y - 24, label.sku)
        c.setFont("Helvetica-Bold", 20)
        c.drawString(x + 12, y - 53, format_money(label.new_price, currency))
        c.setFont("Helvetica", 8)
        c.drawString(x + 142, y - 48, f"Was {format_money(label.old_price, currency)}")
        c.drawString(x + 142, y - 60, f"Lot: {(label.lot_id or '')[:14]}")
        c.drawString(x + 12, y - 71, "POS PRICE MUST MATCH")
    c.save()
    return buffer.getvalue()


def sample_invoice_pdf(rows: list[tuple[str, str, float, float]], *, supplier_name: str, supplier_id: str,
                       invoice_no: str, invoice_date: str) -> bytes:
    """A machine-readable demonstration invoice: rows are (supplier_sku, description, qty billed, unit cost)."""
    if not rows:
        raise ValueError("Invoice must have lines.")
    buffer, c = _canvas()
    c.setTitle("Sample Supplier Invoice - StockPilot")
    c.setFont("Helvetica-Bold", 18)
    c.drawString(45, 735, "SAMPLE WHOLESALE INVOICE")
    c.setFont("Helvetica", 10)
    c.drawString(45, 708, f"Supplier: {supplier_name}   ({supplier_id})")
    c.drawString(45, 691, f"Invoice: {invoice_no}       Date: {invoice_date}")
    c.setFont("Helvetica-Bold", 9)
    c.drawString(45, 659, "Supplier item code / Description / Billed units / Unit cost")
    c.setFont("Courier", 9)
    y = 638
    for code, description, qty, cost in rows:
        c.drawString(45, y, f"LINE | {code} | {description.replace('|', ' ')} | {qty:g} | {cost:.2f}"[:105])
        y -= 22
    c.setFont("Helvetica", 10)
    c.drawString(45, y - 32, "Billed quantity may differ from physically delivered quantity.")
    c.drawString(45, y - 48, "Always verify received amounts before posting to inventory.")
    c.save()
    return buffer.getvalue()
