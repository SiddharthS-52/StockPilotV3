"""Small PDF fixtures built with reportlab (test-only)."""
from __future__ import annotations

import io

from pypdf import PdfWriter
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen.canvas import Canvas


def make_pdf(lines: list[str], *, pages: int = 1, font: str = "Courier") -> bytes:
    buffer = io.BytesIO()
    canvas = Canvas(buffer, pagesize=letter)
    for _ in range(pages):
        canvas.setFont(font, 9)
        y = 740
        for line in lines:
            canvas.drawString(45, y, line)
            y -= 14
        canvas.showPage()
    canvas.save()
    return buffer.getvalue()


def shapes_only_pdf() -> bytes:
    """A page with graphics but no text, like a scan."""
    buffer = io.BytesIO()
    canvas = Canvas(buffer, pagesize=letter)
    canvas.rect(50, 50, 300, 400, fill=1)
    canvas.save()
    return buffer.getvalue()


def encrypted_pdf(password: str = "secret") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt(password)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()
