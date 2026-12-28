"""Barcode values: normalisation, check digits and product lookup (plan step 1.10, ADR 0005).

DECODING a barcode from a camera image happens in the BROWSER (native BarcodeDetector, with a
ZXing-JS fallback); the server never receives images. V2 decoded on the server with `pyzbar`,
which needs the ZBar system library and cannot work behind a React dashboard. What the server
keeps is everything that needs the catalogue: cleaning up what a scanner sends, recognising a
misread, and matching a code to a product.

Matching order: exact SKU, then exact stored barcode, then the same GTIN written another way
(UPC-A 012345678905 is EAN-13 0012345678905). Several products with the same barcode give an
`ambiguous` result with all candidates, never a silent first pick.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping

GTIN_LENGTHS = (8, 12, 13, 14)
_PREFIX = re.compile(r"^\](?:[A-Za-z][0-9A-Za-z])")          # symbology identifier some scanners prepend, e.g. ']E0'
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def normalize_scan(value) -> str:
    """What a scanner or text box sent, cleaned: no control characters (a trailing Enter), no
    symbology prefix, no spaces or dashes inside an all-digit code."""
    text = _CONTROL.sub("", "" if value is None else str(value)).strip()
    text = _PREFIX.sub("", text)
    squeezed = re.sub(r"[\s-]", "", text)
    return squeezed if squeezed.isdigit() else text


def gtin_check_digit_ok(code: str) -> bool:
    """True for a valid EAN-8, UPC-A, EAN-13 or GTIN-14 (mod-10 check digit)."""
    if not code.isdigit() or len(code) not in GTIN_LENGTHS:
        return False
    digits = [int(c) for c in code]
    body, check = digits[:-1], digits[-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def _same_gtin(a: str, b: str) -> bool:
    return a.isdigit() and b.isdigit() and a.lstrip("0") == b.lstrip("0") and a.lstrip("0") != ""


@dataclass(frozen=True)
class ScanResult:
    status: str                      # match | ambiguous | not_found | invalid | empty
    value: str                       # the cleaned code
    skus: tuple[str, ...] = ()       # matching product SKUs (one for match, several for ambiguous)
    matched_on: str | None = None    # sku | barcode | gtin
    note: str = ""


def resolve_scan(value, products: Iterable[Mapping]) -> ScanResult:
    code = normalize_scan(value)
    if not code:
        return ScanResult("empty", code, note="nothing was scanned")
    catalog = [(str(p["sku"]).strip(), str(p.get("barcode") or "").strip()) for p in products]

    exact_sku = [sku for sku, _ in catalog if sku == code]
    if exact_sku:
        return ScanResult("match", code, (exact_sku[0],), "sku")
    exact_barcode = sorted({sku for sku, barcode in catalog if barcode and barcode == code})
    if exact_barcode:
        return _found(code, exact_barcode, "barcode")
    same_gtin = sorted({sku for sku, barcode in catalog if barcode and _same_gtin(barcode, code)})
    if same_gtin:
        return _found(code, same_gtin, "gtin")
    if code.isdigit() and len(code) in GTIN_LENGTHS and not gtin_check_digit_ok(code):
        return ScanResult("invalid", code, note="the check digit does not match, so the code was probably misread; scan again")
    return ScanResult("not_found", code, note="no product has this SKU or barcode")


def _found(code: str, skus: list[str], matched_on: str) -> ScanResult:
    if len(skus) == 1:
        return ScanResult("match", code, tuple(skus), matched_on)
    return ScanResult("ambiguous", code, tuple(skus), matched_on,
                      f"{len(skus)} products share this barcode; choose the right one and fix the catalogue")


def barcodes_with_bad_check_digits(products: Iterable[Mapping]) -> list[str]:
    """SKUs whose catalogue barcode looks like a GTIN but fails the check digit (likely a typo)."""
    bad = []
    for p in products:
        barcode = str(p.get("barcode") or "").strip()
        if barcode.isdigit() and len(barcode) in GTIN_LENGTHS and not gtin_check_digit_ok(barcode):
            bad.append(str(p["sku"]))
    return bad
