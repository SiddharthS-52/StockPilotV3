"""Step 1.10: barcode decoding moved to the browser; the server cleans, validates and looks codes up."""
from __future__ import annotations

import pytest

from app.domain.barcodes import (barcodes_with_bad_check_digits, gtin_check_digit_ok, normalize_scan, resolve_scan)

PRODUCTS = [
    {"sku": "NUT-001", "barcode": "4006381333931"},          # valid EAN-13
    {"sku": "NUT-002", "barcode": "036000291452"},           # valid UPC-A
    {"sku": "NUT-003", "barcode": "73513537"},               # valid EAN-8
    {"sku": "HOM-001", "barcode": "630000000001"},           # internal code, not a valid GTIN
    {"sku": "KIT-003", "barcode": "630001230012"},           # deliberate duplicate barcode (as in the demo data)
    {"sku": "KIT-004", "barcode": "630001230012"},
    {"sku": "12345", "barcode": ""},                         # numeric SKU
    {"sku": "ABC-1", "barcode": None},
]


def independent_check_digit(body: str) -> int:
    """Second implementation, used only to cross-check the module (GS1 weights 3,1,3,1... from the right)."""
    total = 0
    for position, char in enumerate(reversed(body)):
        total += int(char) * (3 if position % 2 == 0 else 1)
    return (-total) % 10


@pytest.mark.parametrize("code", ["4006381333931", "036000291452", "73513537", "96385074", "5901234123457"])
def test_known_valid_gtins(code):
    assert gtin_check_digit_ok(code)


@pytest.mark.parametrize("code", ["4006381333932", "036000291453", "73513538", "123", "abcdefghijklm", "", "400638133393"])
def test_invalid_or_non_gtin_codes(code):
    assert not gtin_check_digit_ok(code)


def test_check_digit_agrees_with_an_independent_implementation_for_all_lengths():
    for length in (8, 12, 13, 14):
        for seed in range(200):
            body = str((seed * 7919 + 12345) * 104729).zfill(length - 1)[:length - 1]
            assert gtin_check_digit_ok(body + str(independent_check_digit(body)))
            assert not gtin_check_digit_ok(body + str((independent_check_digit(body) + 1) % 10))


@pytest.mark.parametrize("raw,clean", [
    ("4006381333931\r\n", "4006381333931"), (" 4006381333931 ", "4006381333931"), ("\t4006381333931\x00", "4006381333931"),
    ("]E04006381333931", "4006381333931"), ("4006 3813 33931", "4006381333931"), ("4006-3813-33931", "4006381333931"),
    ("NUT-001", "NUT-001"), ("NUT 001", "NUT 001"), (None, ""), ("   ", "")])
def test_what_a_scanner_sends_is_cleaned(raw, clean):
    assert normalize_scan(raw) == clean


def test_exact_sku_and_barcode_matches():
    assert resolve_scan("NUT-001", PRODUCTS).skus == ("NUT-001",) and resolve_scan("NUT-001", PRODUCTS).matched_on == "sku"
    result = resolve_scan("4006381333931\r\n", PRODUCTS)
    assert (result.status, result.skus, result.matched_on) == ("match", ("NUT-001",), "barcode")
    assert resolve_scan("12345", PRODUCTS).skus == ("12345",)


def test_a_sku_wins_over_a_barcode_that_happens_to_look_the_same():
    products = [{"sku": "630000000001", "barcode": ""}, {"sku": "HOM-001", "barcode": "630000000001"}]
    assert resolve_scan("630000000001", products).skus == ("630000000001",)


def test_the_same_gtin_written_as_upc_a_or_ean_13_matches():
    upc_as_ean = resolve_scan("0036000291452", PRODUCTS)
    assert (upc_as_ean.status, upc_as_ean.skus, upc_as_ean.matched_on) == ("match", ("NUT-002",), "gtin")
    ean_as_upc_catalog = resolve_scan("036000291452", [{"sku": "X", "barcode": "0036000291452"}])
    assert ean_as_upc_catalog.skus == ("X",)


def test_duplicate_barcodes_are_ambiguous_never_a_silent_first_pick():
    result = resolve_scan("630001230012", PRODUCTS)
    assert result.status == "ambiguous" and result.skus == ("KIT-003", "KIT-004") and "share this barcode" in result.note


def test_an_internal_code_with_a_bad_check_digit_still_matches_when_it_is_in_the_catalogue():
    assert resolve_scan("630000000001", PRODUCTS).status == "match"


def test_a_misread_gtin_is_reported_as_invalid_not_as_an_unknown_product():
    result = resolve_scan("4006381333932", PRODUCTS)                       # one digit off a real product
    assert result.status == "invalid" and "scan again" in result.note and result.skus == ()


def test_unknown_and_empty_scans():
    assert resolve_scan("5901234123457", PRODUCTS).status == "not_found"     # valid GTIN, not in the catalogue
    assert resolve_scan("zzz", PRODUCTS).status == "not_found"
    assert resolve_scan("  \r\n", PRODUCTS).status == "empty" and resolve_scan(None, PRODUCTS).status == "empty"


def test_leading_zero_only_codes_do_not_match_everything():
    assert resolve_scan("0000000000000", [{"sku": "A", "barcode": "0"}]).status != "match"


def test_catalogue_barcodes_that_look_like_gtins_but_fail_the_check_digit_are_listed():
    """Informational: typos show up here, and so do internal store codes that merely have a GTIN's length."""
    products = PRODUCTS + [{"sku": "TYPO", "barcode": "4006381333932"}]
    assert barcodes_with_bad_check_digits(products) == ["HOM-001", "KIT-003", "KIT-004", "TYPO"]
    assert barcodes_with_bad_check_digits(PRODUCTS[:3]) == []              # valid GTINs are not listed
