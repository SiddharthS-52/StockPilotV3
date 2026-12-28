"""Decisions D3 (decimal quantities) and D9 (neutral names, currency as configuration)."""
from __future__ import annotations

import ast
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.domain import engine
from app.domain.currency import CurrencyError, format_money, validate_currency
from app.domain.legacy_names import LEGACY_TO_NEUTRAL, neutralize_store, pick
from app.domain.receipts_import import post_daily_receipts
from app.domain.sales_import import analyze_sales_file
from app.domain.ledger import Ledger
from app.domain.lots import LotBook
from app.domain.store_settings import StoreSettings
from tests.support.frames import frames_from_dataset
from tests.support.legacy import legacy_synth
from tests.support.scenarios import TODAY

BACKEND = Path(__file__).resolve().parents[1]
OPEN = date(2026, 10, 22)
D1 = OPEN + timedelta(days=1)


def demo_store():
    return neutralize_store(frames_from_dataset(legacy_synth.dataset(TODAY), TODAY))


def with_sku(store, sku, *, stock, sales_per_day, category="Rice & Grains", cost=2.0, price=5.0, pack=1, days=28):
    """Add one weighed SKU (kg) with fractional stock and sales to a copy of the demo store."""
    store = {**store}
    store["products"] = pd.concat([store["products"], pd.DataFrame([{
        "sku": sku, "item_name": sku, "category": category, "barcode": "9" + sku, "unit": "kg", "unit_price": price,
        "unit_cost": cost, "price_sensitive": 0, "tax_class": "x"}])], ignore_index=True)
    store["baseline"] = pd.concat([store["baseline"], pd.DataFrame([{"sku": sku, "date": store["meta"]["baseline_date"],
                                                                      "closing_units": stock}])], ignore_index=True)
    start = TODAY - timedelta(days=days)
    sales = pd.DataFrame([{"movement_id": f"s-{sku}-{n}", "date": (start + timedelta(days=n)).isoformat(), "sku": sku,
                           "kind": "sale", "units": sales_per_day, "unit_price": price, "unit_cost": np.nan,
                           "source": "t", "note": "", "supplier_id": None} for n in range(days)])
    store["movements"] = pd.concat([store["movements"], sales], ignore_index=True)
    return store


# ---------------------------------------------------------------- exact decimal quantities

def test_fractional_stock_is_added_exactly():
    store = with_sku(demo_store(), "APPLES", stock=Decimal("0.1"), sales_per_day=0)
    extra = pd.DataFrame([{"movement_id": f"r{n}", "date": TODAY.isoformat(), "sku": "APPLES", "kind": "receipt",
                           "units": u, "unit_price": np.nan, "unit_cost": 1.0, "source": "t", "note": "", "supplier_id": None}
                          for n, u in enumerate(["0.2", "0.001"])])
    store["movements"] = pd.concat([store["movements"], extra], ignore_index=True)
    skus = engine.analyze(store, TODAY, now_hour=9)["skus"].set_index("sku")
    assert skus.loc["APPLES", "current_units"] == 0.301                       # 0.1 + 0.2 + 0.001, not 0.30100000000000005


@pytest.mark.parametrize("quantity", ["0.57", "1.005", "2.675", "4.35", "8.2"])
def test_quantities_whose_float_product_falls_just_below_the_thousandth_are_still_exact(quantity):
    """0.57 * 1000 is 569.9999999999999 in floating point; it must still be exactly 570 thousandths."""
    store = with_sku(demo_store(), "APPLES", stock=Decimal(quantity), sales_per_day=0)
    skus = engine.analyze(store, TODAY, now_hour=9)["skus"].set_index("sku")
    assert skus.loc["APPLES", "current_units"] == float(quantity)


def test_float_noise_never_makes_stock_negative():
    store = with_sku(demo_store(), "APPLES", stock=Decimal("0.3"), sales_per_day=0)
    sold = pd.DataFrame([{"movement_id": f"x{n}", "date": TODAY.isoformat(), "sku": "APPLES", "kind": "sale",
                          "units": u, "unit_price": 5.0, "unit_cost": np.nan, "source": "t", "note": "", "supplier_id": None}
                         for n, u in enumerate([0.1, 0.2])])                   # 0.3 - 0.1 - 0.2 is -5.5e-17 in floats
    store["movements"] = pd.concat([store["movements"], sold], ignore_index=True)
    skus = engine.analyze(store, TODAY, now_hour=9)["skus"].set_index("sku")
    assert skus.loc["APPLES", "current_units"] == 0.0


def test_a_weighed_item_reports_fractional_units_everywhere():
    store = with_sku(demo_store(), "APPLES", stock=Decimal("7.25"), sales_per_day=Decimal("2.5"))
    report = engine.analyze(store, TODAY, now_hour=9)
    row = report["skus"].set_index("sku").loc["APPLES"]
    assert row.current_units == 7.25 and row.sold_14d == 35.0
    assert row.diagnostic.startswith("7.25 on hand")                         # 7.25, not 7.250000000000001 or 7
    assert row.suggested_order_units == int(row.suggested_order_units)       # orders stay whole units/cases
    assert row.inventory_value == round(7.25 * 2.0, 2)


def test_integer_quantities_still_print_without_a_decimal_point():
    row = engine.analyze(demo_store(), TODAY, now_hour=9)["skus"].iloc[0]
    assert re.match(r"^\d+ (on hand|units on hand)", row.diagnostic)


def test_decimal_objects_from_a_database_are_accepted():
    store = demo_store()
    movements = store["movements"].copy()
    for column in ("units", "unit_price", "unit_cost"):
        movements[column] = [None if pd.isna(v) else Decimal(str(v)) for v in movements[column]]
    movements["units"] = movements["units"].astype(object)
    base = engine.analyze(demo_store(), TODAY, now_hour=9)
    as_decimal = engine.analyze({**store, "movements": movements,
                                 "baseline": store["baseline"].assign(closing_units=[Decimal(int(v)) for v in store["baseline"].closing_units])},
                                TODAY, now_hour=9)
    pd.testing.assert_frame_equal(base["skus"], as_decimal["skus"])


@pytest.mark.parametrize("bad", ["0.0001", 1.2345, "1e-4"])
def test_more_than_three_decimals_is_an_error_not_a_silent_rounding(bad):
    store = demo_store()
    store["baseline"] = store["baseline"].astype({"closing_units": "object"})
    store["baseline"].loc[0, "closing_units"] = bad
    with pytest.raises(ValueError, match="more than 3 decimal places"):
        engine.analyze(store, TODAY, now_hour=9)


def test_missing_quantities_are_an_error():
    store = demo_store()
    store["baseline"] = store["baseline"].astype({"closing_units": "float64"})
    store["baseline"].loc[0, "closing_units"] = np.nan
    with pytest.raises(ValueError, match="missing or non-finite"):
        engine.analyze(store, TODAY, now_hour=9)


def test_fractional_lot_remaining_is_exact():
    store = with_sku(demo_store(), "APPLES", stock=20, sales_per_day=0, category="Dairy & Eggs")
    store["lots"] = pd.DataFrame([{"lot_id": "L1", "sku": "APPLES", "received_date": (TODAY - timedelta(days=1)).isoformat(),
                                   "best_before": (TODAY + timedelta(days=2)).isoformat(), "starting_units": 10.5,
                                   "source_ref": ""}])
    sold = pd.DataFrame([{"movement_id": f"z{n}", "date": TODAY.isoformat(), "sku": "APPLES", "kind": "sale", "units": u,
                          "unit_price": 5.0, "unit_cost": np.nan, "source": "t", "note": "", "supplier_id": None}
                         for n, u in enumerate([0.1, 0.2])])
    store["movements"] = pd.concat([store["movements"], sold], ignore_index=True)
    lots = engine.analyze(store, TODAY, now_hour=9)["lots"]
    assert lots.iloc[0].remaining_units == 10.2                              # 10.5 - 0.1 - 0.2 exactly


def test_a_quantity_with_a_pending_order_counts_the_exact_outstanding_units():
    store = with_sku(demo_store(), "APPLES", stock=Decimal("1.5"), sales_per_day=Decimal("2.5"))
    store["orders"] = pd.DataFrame([{"order_id": "PO1", "supplier_id": "SUP-01", "created_date": TODAY.isoformat(),
                                     "delivery_date": TODAY.isoformat(), "status": "Placed", "notes": ""}])
    store["order_lines"] = pd.DataFrame([{"order_id": "PO1", "sku": "APPLES", "qty_ordered": Decimal("10"),
                                          "qty_received": Decimal("4.25"), "unit_cost": 2.0, "case_pack": 1}])
    row = engine.analyze(store, TODAY, now_hour=9)["skus"].set_index("sku").loc["APPLES"]
    assert row.pending_units == 5.75


# ---------------------------------------------------------------- neutral names

def test_engine_output_has_no_currency_suffixed_names():
    report = engine.analyze(demo_store(), TODAY, now_hour=9)
    names = set()
    for key, value in report.items():
        names |= set(value.columns) if isinstance(value, pd.DataFrame) else set(value)
    assert not [n for n in names if n.endswith("_cad")]
    assert {"unit_price", "unit_cost", "inventory_value", "suggested_order_cost", "purchase_budget",
            "excess_value", "margin_opportunity", "impact"} & names == {"unit_price", "unit_cost", "inventory_value",
            "suggested_order_cost", "purchase_budget", "excess_value", "margin_opportunity", "impact"}


def test_the_engine_still_reads_nothing_it_has_not_been_told_about():
    store = demo_store()
    legacy_named = {**store, "products": store["products"].rename(columns={"unit_price": "unit_price_cad"})}
    with pytest.raises(KeyError):
        engine.analyze(legacy_named, TODAY, now_hour=9)                       # V2 names are for migration only


def test_v2_header_names_are_still_accepted_on_import_and_the_neutral_name_wins():
    assert pick({"unit_price_cad": "2.50"}, "unit_price") == "2.50"
    assert pick({"unit_price": "3.00", "unit_price_cad": "2.50"}, "unit_price") == "3.00"
    assert pick({"unit_price": "", "unit_price_cad": "2.50"}, "unit_price") == "2.50"
    rows_v2 = [{"date": D1.isoformat(), "sku": s, "units_sold": 1, "unit_price_cad": "2.00"} for s in ("A", "B")]
    rows_v3 = [{**r, "unit_price": r["unit_price_cad"]} for r in rows_v2]
    for r in rows_v3:
        del r["unit_price_cad"]
    a = analyze_sales_file(rows_v2, ["A", "B"], opening_date=OPEN, store_today=D1 + timedelta(days=1))
    b = analyze_sales_file(rows_v3, ["A", "B"], opening_date=OPEN, store_today=D1 + timedelta(days=1))
    assert a.known_rows == b.known_rows and a.known_rows[0].unit_price == Decimal("2.0000")


def test_receipts_file_accepts_both_cost_headers():
    for header in ("unit_cost", "unit_cost_cad"):
        led, lots = Ledger(), LotBook()
        led.post_opening("A", OPEN, 1)
        result = post_daily_receipts(led, lots, [{"date": D1.isoformat(), "sku": "A", "units_received": 2, header: "3.25"}],
                                     catalog={"A": False}, opening_date=OPEN, store_today=D1, batch_id="B")
        assert result.ok and led.entries[-1].unit_cost == Decimal("3.2500")


def test_the_old_names_exist_only_in_the_migration_module():
    """No identifier or string (other than docstrings) under app/ may contain a `_cad` name."""
    offenders = []
    for path in sorted((BACKEND / "app").rglob("*.py")):
        if path.name == "legacy_names.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                      if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef))
                      and n.body and isinstance(n.body[0], ast.Expr) and isinstance(getattr(n.body[0], "value", None), ast.Constant)}
        for node in ast.walk(tree):
            text = None
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                text = node.value
            elif isinstance(node, ast.Name):
                text = node.id
            elif isinstance(node, ast.Attribute):
                text = node.attr
            elif isinstance(node, ast.arg):
                text = node.arg
            if text and re.search(r"_cad\b", text):
                offenders.append(f"{path.name}:{node.lineno}: {text!r}")
    assert offenders == []


def test_every_v2_name_has_a_neutral_replacement_and_no_collisions_within_a_frame():
    assert all(v and not v.endswith("_cad") for v in LEGACY_TO_NEUTRAL.values())
    for frame in neutralize_store(frames_from_dataset(legacy_synth.dataset(TODAY), TODAY)).values():
        if isinstance(frame, pd.DataFrame):
            assert frame.columns.is_unique


# ---------------------------------------------------------------- currency is configuration

@pytest.mark.parametrize("code,expected", [("CAD", "CA$1,234.50"), ("usd", "US$1,234.50"), ("EUR", "\u20ac1,234.50"),
                                           ("JPY", "JPY 1,234.50")])
def test_money_is_formatted_in_the_store_currency(code, expected):
    assert format_money(1234.5, code) == expected


def test_negative_missing_and_invalid_values():
    assert format_money(-5, "CAD") == "-CA$5.00"
    assert format_money(None, "CAD") == "Cost missing" and format_money(float("nan"), "CAD") == "Cost missing"
    assert format_money(float("inf"), "CAD", missing="n/a") == "n/a" and format_money("abc", "CAD") == "Cost missing"


@pytest.mark.parametrize("bad", [None, "", "CA", "CAD1", "12$", 5])
def test_currency_must_be_an_explicit_three_letter_code(bad):
    with pytest.raises(CurrencyError):
        validate_currency(bad)
    with pytest.raises(CurrencyError):
        format_money(1, bad)


def test_store_settings_bundle_the_explicit_zone_and_currency():
    settings = StoreSettings.from_config({"timezone": "America/Vancouver", "currency": "cad", "day_starts_at": "03:00"})
    assert settings.money(10) == "CA$10.00" and settings.clock().rollover.hour == 3
    for bad in ({"currency": "CAD"}, {"timezone": "America/Toronto"}, {"timezone": "Nowhere/Land", "currency": "CAD"},
                {"timezone": "America/Toronto", "currency": "dollars"}):
        with pytest.raises(ValueError):
            StoreSettings.from_config(bad)
