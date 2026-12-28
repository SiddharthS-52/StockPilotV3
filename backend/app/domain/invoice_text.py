"""Reading supplier invoices from CSV and text PDFs (plan step 1.10, ADR 0005).

V2 read PDFs with PyMuPDF, which is licensed AGPL-3.0 (or commercial from Artifex). Offering
AGPL code inside a network-served closed-source product obliges us to publish our own source,
so it is replaced by `pypdf` (BSD-3-Clause, pure Python, small enough for a serverless function).

Scope (decision D6): CSV and PDFs with selectable text. Photos and scanned PDFs need OCR, which
is not supported yet and is refused with a clear message rather than guessed at.

Safety: invoices come from outside, so a file is size- and page-limited, encrypted or damaged
PDFs are refused, and nothing here executes or fetches anything. Only structured lines come out;
the raw text is never trusted or passed on as instructions.

A parsed line carries what the invoice BILLED. `qty_received` is deliberately unset: only
quantities a person confirms against the delivery may reach stock (see `receiving.py`).
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Iterable

import pandas as pd
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .legacy_names import HEADER_ALIASES, pick

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 20
MAX_TEXT_CHARS = 500_000
MAX_CSV_ROWS = 5_000

PIPE_LINE = re.compile(
    r"^\s*LINE\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*(\d+(?:\.\d{1,3})?)\s*\|\s*\$?(\d+(?:\.\d{1,4})?)\s*$", re.I)
COLUMN_LINE = re.compile(
    r"^\s*([A-Za-z0-9-]{4,})\s{2,}(.{4,}?)\s{2,}(\d+(?:\.\d{1,3})?)\s{2,}\$?(\d+(?:\.\d{2,4})?)\s*$")
PRICE_AT_END = re.compile(r"\$?\d+\.\d{2,4}\s*$")
NOT_AN_ITEM = re.compile(r"\b(sub\s*-?total|total|tax|gst|hst|pst|qst|balance|amount due|invoice|date|page)\b", re.I)


class DocumentError(ValueError):
    """The file cannot be used as given."""


class UnsupportedDocument(DocumentError):
    """A kind of document we deliberately do not read yet (photos, scans)."""


@dataclass(frozen=True)
class ParsedLine:
    line_no: int
    supplier_sku: str
    description: str
    qty_billed: Decimal
    unit_cost: Decimal
    qty_received: Decimal | None = None      # unconfirmed on purpose
    best_before: date | None = None
    sku: str | None = None                   # store SKU if the file already says so


@dataclass(frozen=True)
class ParsedInvoice:
    source: str                              # pdf | csv
    lines: tuple[ParsedLine, ...]
    unmatched: tuple[str, ...] = ()          # lines that look like items but were not understood: show to a person


def extract_pdf_text(data: bytes) -> tuple[str, str]:
    """(plain text, layout text) of a PDF with selectable text. Raises DocumentError otherwise."""
    if not data:
        raise DocumentError("the file is empty")
    if len(data) > MAX_BYTES:
        raise DocumentError(f"the file is larger than {MAX_BYTES // (1024 * 1024)} MB")
    if not data.lstrip()[:5] == b"%PDF-":
        raise DocumentError("this is not a PDF file")
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise DocumentError("password-protected PDFs are not supported")
        if len(reader.pages) > MAX_PAGES:
            raise DocumentError(f"the PDF has more than {MAX_PAGES} pages")
        plain = "\n".join((page.extract_text() or "") for page in reader.pages)
        layout = "\n".join((page.extract_text(extraction_mode="layout") or "") for page in reader.pages)
    except DocumentError:
        raise
    except (PyPdfError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError, OSError) as exc:
        raise DocumentError(f"could not read this PDF: {type(exc).__name__}") from None
    if len(plain) > MAX_TEXT_CHARS:
        raise DocumentError("the PDF contains too much text to process")
    if not plain.strip():
        raise UnsupportedDocument("this PDF has no selectable text (a scan or photo). Reading scans needs OCR, "
                                  "which is not supported yet; use the invoice CSV template instead")
    return plain, layout


def parse_invoice_text(text: str) -> ParsedInvoice:
    """Lines in the `LINE | code | description | qty | cost` format or aligned columns."""
    lines: list[ParsedLine] = []
    unmatched: list[str] = []
    for raw in text.splitlines():
        match = PIPE_LINE.match(raw.strip()) or COLUMN_LINE.match(raw.rstrip())
        if match:
            code, description, qty, cost = match.groups()
            lines.append(ParsedLine(len(lines) + 1, code.strip(), description.strip(), Decimal(qty), Decimal(cost)))
        elif PRICE_AT_END.search(raw) and not NOT_AN_ITEM.search(raw) and len(raw.split()) >= 3:
            unmatched.append(raw.strip())
    return ParsedInvoice("pdf", tuple(lines), tuple(unmatched))


def _decimal(value, name: str, row: int, errors: list[str], *, required: bool, places: int) -> Decimal | None:
    text = "" if value is None else str(value).strip()
    if not text:
        if required:
            errors.append(f"row {row}: {name} is required")
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        errors.append(f"row {row}: {name} must be a number, got {value!r}")
        return None
    if not number.is_finite() or number < 0 or number != number.quantize(Decimal(1).scaleb(-places)):
        errors.append(f"row {row}: {name} must be zero or more with at most {places} decimals, got {value!r}")
        return None
    return number


def parse_invoice_csv(data: bytes) -> ParsedInvoice:
    if len(data) > MAX_BYTES:
        raise DocumentError(f"the file is larger than {MAX_BYTES // (1024 * 1024)} MB")
    try:
        frame = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False)
    except (pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeDecodeError, ValueError) as exc:
        raise DocumentError(f"could not read this CSV: {type(exc).__name__}") from None
    if len(frame) > MAX_CSV_ROWS:
        raise DocumentError(f"the CSV has more than {MAX_CSV_ROWS} rows")
    columns = set(frame.columns)
    missing = [c for c in ("supplier_sku", "description", "qty_billed") if c not in columns]
    if not ({"unit_cost", HEADER_ALIASES["unit_cost"]} & columns):
        missing.append("unit_cost")
    if missing:
        raise DocumentError("missing columns: " + ", ".join(missing))
    errors: list[str] = []
    lines: list[ParsedLine] = []
    for number, row in enumerate(frame.to_dict("records"), start=1):
        sku_code = str(row["supplier_sku"]).strip()
        if not sku_code:
            errors.append(f"row {number}: supplier_sku is empty")
            continue
        billed = _decimal(row["qty_billed"], "qty_billed", number, errors, required=True, places=3)
        cost = _decimal(pick(row, "unit_cost"), "unit_cost", number, errors, required=True, places=4)
        received = _decimal(row.get("qty_received"), "qty_received", number, errors, required=False, places=3)
        best_before = None
        text = str(row.get("best_before", "")).strip()
        if text:
            try:
                best_before = date.fromisoformat(text[:10])
            except ValueError:
                errors.append(f"row {number}: best_before must be YYYY-MM-DD, got {text!r}")
        if billed is None or cost is None:
            continue
        lines.append(ParsedLine(number, sku_code, str(row["description"]).strip(), billed, cost, received, best_before,
                                str(row.get("sku", "")).strip() or None))
    if errors:
        raise DocumentError("; ".join(errors[:10]) + (f" (and {len(errors) - 10} more)" if len(errors) > 10 else ""))
    return ParsedInvoice("csv", tuple(lines))


def read_invoice_file(data: bytes, filename: str) -> ParsedInvoice:
    """Dispatch on the file type. CSV and text PDFs only (decision D6)."""
    name = (filename or "").lower().strip()
    if name.endswith(".csv"):
        return parse_invoice_csv(data)
    if name.endswith(".pdf"):
        plain, layout = extract_pdf_text(data)
        parsed = parse_invoice_text(plain)
        return parsed if parsed.lines else parse_invoice_text(layout)
    if name.endswith((".png", ".jpg", ".jpeg", ".webp", ".heic", ".tif", ".tiff")):
        raise UnsupportedDocument("photos of invoices are not supported yet (they need OCR); "
                                  "use the invoice CSV template or a PDF with selectable text")
    raise DocumentError("use a CSV or a PDF with selectable text")
