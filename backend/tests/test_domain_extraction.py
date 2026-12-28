"""Rules of the modules extracted from V2's store (plan step 1.8), one module at a time."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import pytest
from pypdf import PdfReader

from app.domain import documents
from app.domain.catalog import Catalog, CatalogError, Product, parse_cutoff, parse_weekdays, validate_policy, validate_supplier
from app.domain.cost_history import CostBook, PriceBook
from app.domain.dispositions import DispositionError, dispose
from app.domain.invoice_text import ParsedLine
from app.domain.invoices import InvoiceBook, InvoiceBookError
from app.domain.ledger import Ledger, LedgerError
from app.domain.lots import Lot, LotBook
from app.domain.markdowns import MarkdownBook, MarkdownError
from app.domain.onboarding import OnboardingError, validate_history
from app.domain.pricing import PricingError, set_regular_price
from app.domain.purchase_orders import Order, OrderBook, OrderError
from app.domain.quarantine import Quarantine, QuarantineError
from app.domain.receiving import PoLine, PurchaseOrder
from app.synthetic import dataset

D = Decimal
OPEN = date(2026, 10, 22)
D1, D2 = OPEN + timedelta(days=1), OPEN + timedelta(days=2)
POLICY = dict(low_days=3, target_days=6, high_days=12, lead_days=2, target_margin=0.3, track_dates=1,
              silent_zero_days=3, max_markdown_pct=0.35)


# ---------------------------------------------------------------- catalogue

@pytest.mark.parametrize("change,message", [
    ({"low_days": 6}, "low < target < high"), ({"target_days": 20}, "low < target < high"),
    ({"lead_days": 22}, "low < target < high"), ({"high_days": 181}, "low < target < high"),
    ({"target_margin": 0.04}, "5% to 80%"), ({"target_margin": 0.81}, "5% to 80%"),
    ({"max_markdown_pct": 0.9}, "0% to 80%"), ({"track_dates": 2}, "0 or 1"),
    ({"low_days": 1.5}, "whole number"), ({"silent_zero_days": 0}, "cannot be less than 1")])
def test_policy_rules(change, message):
    with pytest.raises(CatalogError, match=message):
        validate_policy("Dairy", {**POLICY, **change})
    assert validate_policy("Dairy", POLICY).target_days == 6


@pytest.mark.parametrize("value,ok", [("0,3", "0,3"), (" 1, 4 ", "1,4"), ("6", "6")])
def test_weekdays_and_cutoff_accept_valid_values(value, ok):
    assert parse_weekdays(value, "x") == ok
    assert parse_cutoff("15:30") == "15:30"


@pytest.mark.parametrize("bad", ["", "7", "-1", "a,b", ","])
def test_bad_weekdays_are_rejected(bad):
    with pytest.raises(CatalogError):
        parse_weekdays(bad, "order_weekdays")


@pytest.mark.parametrize("bad", ["25:00", "9:00", "12:60", "noon", "12-30", ""])
def test_bad_cutoffs_are_rejected(bad):
    with pytest.raises(CatalogError, match="HH:MM"):
        parse_cutoff(bad)


def make_catalog():
    cat = Catalog()
    for sku, cost in (("A", "2.00"), ("B", None)):
        cat.add_product(Product(sku, sku, "Dairy", "", "each", D("5.00"), D(cost) if cost else None))
    cat.policies["Dairy"] = validate_policy("Dairy", POLICY)
    cat.add_supplier("S1", "Supplier One", "Wholesale", "0,3", "2,5", "15:00", 100, 2)
    return cat


def test_supplier_rules():
    cat = make_catalog()
    for args, message in [(("S1", "Dup", "DSD", "0", "1", "10:00", 0, 1), "already in use"),
                          (("", "x", "DSD", "0", "1", "10:00", 0, 1), "cannot be empty"),
                          (("S2", "x", "Retail", "0", "1", "10:00", 0, 1), "Select Wholesale"),
                          (("S2", "x", "DSD", "0", "1", "10:00", -5, 1), "nonnegative"),
                          (("S2", "x", "DSD", "0", "1", "10:00", 0, 22), "0 to 21")]:
        with pytest.raises(CatalogError, match=message):
            cat.add_supplier(*args)
    cat.set_supplier("S1", {"order_weekdays": "1", "delivery_weekdays": "3", "order_cutoff": "09:00", "minimum_order": 50, "lead_days": 1})
    assert cat.suppliers["S1"].order_weekdays == "1" and cat.suppliers["S1"].minimum_order == D(50)
    with pytest.raises(CatalogError, match="Unknown supplier"):
        cat.set_supplier("ZZ", {})


def test_supplier_item_assignment_rules():
    cat = make_catalog()
    cat.assign_supplier_item("A", "S1", "S1-A", 6)
    cat.add_supplier("S2", "Two", "DSD", "1", "2", "10:00", 0, 1)
    item = cat.assign_supplier_item("A", "S2", "S2-A", 12)
    assert [i.supplier_id for i in cat.supplier_items if i.sku == "A" and i.preferred] == ["S2"]
    assert item.last_case_cost == D("24.00")                                   # unit cost 2.00 x case of 12
    with pytest.raises(CatalogError, match="already assigned to A"):
        cat.assign_supplier_item("B", "S1", "S1-A", 6)
    for args, message in [(("A", "S1", "S1-A", 0), "at least 1"), (("A", "S1", " ", 6), "supplier item code"),
                          (("Z", "S1", "x", 6), "Unknown product"), (("A", "ZZ", "x", 6), "Unknown supplier")]:
        with pytest.raises(CatalogError, match=message):
            cat.assign_supplier_item(*args)


def test_barcode_rules():
    cat = make_catalog()
    cat.set_barcode("A", "6300000000001")
    with pytest.raises(CatalogError, match="another item"):
        cat.set_barcode("B", "6300000000001")
    with pytest.raises(CatalogError, match="at least 6"):
        cat.set_barcode("B", "123")
    with pytest.raises(CatalogError, match="Unknown product"):
        cat.set_barcode("Z", "6300000000009")


def test_catalogue_frames_use_current_cost_and_price_and_flag_missing_cost():
    cat = make_catalog()
    frame = cat.products_frame({"B": D("3.10")}, {"A": D("5.50")}).set_index("sku")
    assert frame.loc["B", "unit_cost"] == 3.10 and frame.loc["A", "unit_price"] == 5.50
    assert pd.isna(cat.products_frame().set_index("sku").loc["B", "unit_cost"])
    assert cat.tracks_dates() == {"A": True, "B": True}


# ---------------------------------------------------------------- purchase orders

def lines(**over):
    base = {"sku": "A", "order_units": 12, "case_pack": 6, "unit_cost": "2.00"}
    return [{**base, **over}]


def test_order_lifecycle_and_rules():
    book = OrderBook()
    order = book.create_draft("S1", lines(), D2, D1, ["S1"])
    assert (order.order_id, order.status, order.subtotal) == ("PO-0001", "Draft", D("24.00"))
    with pytest.raises(OrderError, match="draft already exists"):
        book.create_draft("S1", lines(), D2, D1, ["S1"])
    with pytest.raises(OrderError, match="minimum not met"):
        book.place(order.order_id, 100)
    assert book.get(order.order_id).status == "Draft"
    assert book.place(order.order_id, 24).status == "Placed"
    with pytest.raises(OrderError, match="Only an unapproved draft"):
        book.cancel(order.order_id)
    other = book.create_draft("S2", lines(), D2, D1, ["S1", "S2"])
    assert book.cancel(other.order_id).status == "Cancelled"
    assert [o.order_id for o in book.open_orders("S1")] == ["PO-0001"]


@pytest.mark.parametrize("bad,message", [
    (lines(order_units=10), "whole case packs"), (lines(unit_cost=0), "greater than zero"),
    ([], "No recommended items"), (lines(order_units=0), "at least one quantity")])
def test_bad_orders_are_rejected(bad, message):
    with pytest.raises(OrderError, match=message):
        OrderBook().create_draft("S1", bad, D2, D1, ["S1"])
    with pytest.raises(OrderError, match="Unknown supplier"):
        OrderBook().create_draft("Z", lines(), D2, D1, ["S1"])


def test_a_received_order_updates_its_lines_and_status():
    book = OrderBook()
    order = book.create_draft("S1", lines(order_units=12), D2, D1, ["S1"])
    book.place(order.order_id, 0)
    after = PurchaseOrder(order.order_id, "S1", "Partially received", (PoLine("A", D(12), D(5), D("2.00")),))
    stored = book.apply_receipt(after)
    assert stored.status == "Partially received" and stored.lines[0].qty_received == D(5)
    orders, order_lines = book.frames()
    assert orders.iloc[0].status == "Partially received" and order_lines.iloc[0].qty_received == 5.0
    assert book.to_receiving(order.order_id).lines[0].qty_received == D(5)
    with pytest.raises(OrderError, match="not found"):
        book.get("nope")


# ---------------------------------------------------------------- dispositions

@pytest.fixture
def stock():
    led, lots = Ledger(), LotBook()
    led.post_opening("A", OPEN, 20)
    lots.add(Lot("L1", "A", OPEN, OPEN + timedelta(days=10), D(10), None, "opening", None, None))
    lots.add(Lot("LB", "B", OPEN, OPEN + timedelta(days=10), D(10), None, "opening", None, None))
    return led, lots


@pytest.mark.parametrize("kwargs,message", [
    (dict(kind="theft", units=1), "waste, donation or surplus"), (dict(kind="waste", units=0), "greater than zero"),
    (dict(kind="surplus_sale", units=1), "selling price"), (dict(kind="surplus_sale", units=1, unit_price=0), "selling price"),
    (dict(kind="waste", units=1, lot_id="LB"), "does not belong"), (dict(kind="waste", units=1, lot_id="GHOST"), "does not belong")])
def test_bad_dispositions_are_rejected(stock, kwargs, message):
    led, lots = stock
    with pytest.raises(DispositionError, match=message):
        dispose(led, lots, sku="A", on=D1, **kwargs)
    assert led.balance("A") == D(20)


def test_a_disposal_names_its_lot_and_cannot_pre_date_it(stock):
    led, lots = stock
    entry = dispose(led, lots, sku="A", units="2.5", kind="waste", on=D1, lot_id="L1")
    assert entry.lot_id == "L1" and entry.delta == D("-2.500") and led.lot_links() == [(entry.entry_id, "L1", D("2.500"))]
    with pytest.raises(DispositionError, match="before the lot was received"):
        dispose(led, lots, sku="A", units=1, kind="waste", on=OPEN - timedelta(days=1), lot_id="L1")
    led.reverse(entry.entry_id, reason="x")
    assert led.lot_links() == []


def test_a_surplus_sale_records_the_recovered_price(stock):
    led, lots = stock
    entry = dispose(led, lots, sku="A", units=3, kind="surplus_sale", on=D1, unit_price="1.50")
    assert entry.unit_price == D("1.5000") and led.balance("A") == D(17)


# ---------------------------------------------------------------- quarantine

def test_quarantine_resolution_rules():
    led = Ledger()
    led.post_opening("A", OPEN, 10)
    q = Quarantine()
    item = q.add_unknown_sale(D1, "X1", 2, "3.50")
    assert q.add_unknown_sale(D1, "X1", 5, "3.50").reported_qty == D(5)            # still open: replaced, not duplicated
    assert len(q.items()) == 1
    with pytest.raises(QuarantineError, match="existing product"):
        q.resolve_unknown_sale(item.issue_id, "NOPE", led, ["A"])
    assert "Matched POS code X1 to A" in q.resolve_unknown_sale(item.issue_id, "A", led, ["A"])
    assert led.balance("A") == D(5)
    with pytest.raises(QuarantineError, match="no longer open"):
        q.exclude(item.issue_id)
    assert q.add_unknown_sale(D1, "X1", 9, "3.50").status == "resolved"            # a resolved item is never reopened
    with pytest.raises(QuarantineError, match="not found"):
        q.get("zzz")


def test_a_bad_count_is_resolved_by_a_verified_count_and_excluding_is_recorded():
    led = Ledger()
    led.post_opening("A", OPEN, 10)
    q = Quarantine()
    bad = q.add_impossible_count("DQ-COUNT-1", "A", D1, -3)
    with pytest.raises(QuarantineError, match="Use an available resolution"):
        q.resolve_unknown_sale(bad.issue_id, "A", led, ["A"])
    count = q.resolve_count(bad.issue_id, 12, led, D1)
    assert (count.expected, count.counted) == (D(10), D(12)) and led.balance("A") == D(12)
    assert q.get(bad.issue_id).resolution == "Counted 12.000 units; adjustment +2.000"
    other = q.add_unknown_sale(D1, "X2", 1, "2.00")
    assert "no stock movement posted" in q.exclude(other.issue_id) and led.balance("A") == D(12)
    frame = q.to_frame()
    assert set(frame.status) == {"resolved"} and {"issue_id", "reported_onhand", "resolution"} <= set(frame.columns)


# ---------------------------------------------------------------- invoices

def parsed(sku="S1-A", qty="6", cost="2.00"):
    return [ParsedLine(1, sku, "Item A", D(qty), D(cost))]


def add(book, **kw):
    args = dict(supplier_id="S1", invoice_no="1042", invoice_date=D1, source_name="f.csv", known_suppliers=["S1"],
                supplier_items={("S1", "S1-A"): "A"}, known_skus=["A", "B"])
    args.update(kw)
    return book.add_pending(parsed() if "lines" not in kw else kw.pop("lines"), **args)


def test_invoice_book_rules():
    book = InvoiceBook()
    inv = add(book)
    assert inv.status == "Pending" and inv.lines[0].sku == "A" and inv.lines[0].match_note == "Saved supplier mapping"
    with pytest.raises(InvoiceBookError, match="already imported"):
        add(book)
    with pytest.raises(InvoiceBookError, match="Unknown supplier"):
        add(book, supplier_id="ZZ", invoice_no="9")
    with pytest.raises(InvoiceBookError, match="no lines"):
        book.add_pending([], supplier_id="S1", invoice_no="5", invoice_date=D1, source_name="x", known_suppliers=["S1"],
                         supplier_items={}, known_skus=["A"])
    unmatched = book.add_pending(parsed("ZZZ"), supplier_id="S1", invoice_no="2", invoice_date=D1, source_name="x",
                                 known_suppliers=["S1"], supplier_items={}, known_skus=["A"])
    assert unmatched.lines[0].sku is None and unmatched.lines[0].match_note == "Confirm mapping"
    assert book.mark_posted(inv.invoice_id, None).status == "Posted"
    with pytest.raises(InvoiceBookError, match="already posted or cancelled"):
        book.mark_posted(inv.invoice_id, None)
    with pytest.raises(InvoiceBookError, match="already posted or cancelled"):
        book.cancel(inv.invoice_id)
    assert [i.invoice_no for i in book.pending()] == ["2"]
    invoices, lines_frame = book.frames()
    assert set(invoices.status) == {"Posted", "Pending"} and len(lines_frame) == 2


# ---------------------------------------------------------------- prices

def test_regular_price_may_not_be_below_the_verified_cost():
    prices, costs = PriceBook(), CostBook()
    costs.set("A", "4.00", effective_on=OPEN, source_type="manual", actor="o")
    with pytest.raises(PricingError, match="below verified unit cost"):
        set_regular_price(prices, costs, "A", "3.99", on=D1, actor="o")
    assert set_regular_price(prices, costs, "A", "4.00", on=D1, actor="o").new_value == D("4.0000")      # equal is allowed
    event = set_regular_price(prices, costs, "A", "5.00", on=D1, actor="o", approved_by="boss")
    assert event.approved_by == "boss" and event.old_value == D("4.0000")
    for bad in ("0", "-1", "abc", "nan"):
        with pytest.raises(PricingError):
            set_regular_price(prices, costs, "A", bad, on=D1, actor="o")
    assert set_regular_price(prices, costs, "NEW", "1.00", on=D1, actor="o").old_value is None       # no cost known: allowed


# ---------------------------------------------------------------- markdown labels

def test_markdown_label_rules():
    lots = LotBook()
    lots.add(Lot("L1", "A", OPEN, OPEN + timedelta(days=3), D(5), None, "opening", None, None))
    book = MarkdownBook()
    label = book.prepare(sku="A", lot_id="L1", discount="0.25", qty=2, on=D1, current_price="3.99", max_markdown_pct=0.35, lots=lots)
    assert (label.old_price, label.new_price, label.status) == (D("3.99"), D("2.99"), "Label prepared")      # 3.9900 x 0.75 = 2.9925
    for kw, message in [(dict(discount="0"), "between 0 and 100"), (dict(discount="1"), "between 0 and 100"),
                        (dict(discount="0.5"), "category maximum"), (dict(qty=0), "greater than zero"),
                        (dict(lot_id="NOPE"), "Lot not found"), (dict(sku="B"), "Lot not found")]:
        args = dict(sku="A", lot_id="L1", discount="0.25", qty=1, on=D1, current_price="3.99", max_markdown_pct=0.35, lots=lots)
        args.update(kw)
        with pytest.raises(MarkdownError, match=message):
            book.prepare(**args)
    assert len(book.labels) == 1


# ---------------------------------------------------------------- onboarding

def history(**changes):
    d = dataset(date(2026, 10, 23))
    h = {"sales_history": d["sales_history"], "purchases_history": d["purchases_history"],
         "inventory_history": d["inventory_history"], "products": d["products"]}
    h.update(changes)
    return {k: v.copy() for k, v in h.items()}


def test_valid_history_becomes_an_opening_balance():
    plan = run_validate(history())
    assert plan.opening_date == OPEN and len(plan.opening) == 50 and plan.opening["NUT-001"] >= 0
    assert len(plan.sales) == len(history()["sales_history"].groupby(["date", "sku"]))


def run_validate(h):
    return validate_history(h["sales_history"], h["purchases_history"], h["inventory_history"], h.get("products"))


def break_it(mutator, key="inventory_history"):
    h = history()
    mutator(h[key])
    return h


@pytest.mark.parametrize("name,mutate,key,message", [
    ("closing", lambda f: f.__setitem__("closing_stock_units", f.closing_stock_units.where(f.index != 100, f.closing_stock_units + 1)),
     "inventory_history", "closing balance does not reconcile"),
    ("opening", lambda f: f.__setitem__("opening_stock_units", f.opening_stock_units.where(f.index != 200, f.opening_stock_units + 1)),
     "inventory_history", "does not reconcile"),
    ("unknown sku", lambda f: f.__setitem__("sku", f.sku.where(f.index != 0, "GHOST")), "sales_history", "unknown SKU"),
    ("after final day", lambda f: f.__setitem__("date", f.date.where(f.index != 0, "2026-12-31")), "sales_history", "after the final inventory snapshot"),
    ("negative units", lambda f: f.__setitem__("units_sold", f.units_sold.where(f.index != 0, -1)), "sales_history", "cannot be negative"),
    ("fraction", lambda f: f.__setitem__("units_sold", f.units_sold.astype(float).where(f.index != 0, 1.2345)), "sales_history", "more than 3 decimal"),
    ("bad date", lambda f: f.__setitem__("date", f.date.where(f.index != 0, "soon")), "sales_history", "Invalid date"),
    ("zero price", lambda f: f.__setitem__("unit_price", f.unit_price.where(f.index != 0, 0)), "sales_history", "greater than zero"),
])
def test_history_that_does_not_reconcile_is_rejected(name, mutate, key, message):
    with pytest.raises(OnboardingError, match=message):
        run_validate(break_it(mutate, key))


def test_other_structural_problems_are_rejected():
    h = history()
    h["inventory_history"] = h["inventory_history"].query("not (sku == 'NUT-001' and date == '2026-10-22')")
    with pytest.raises(OnboardingError, match="same final historical day"):
        run_validate(h)
    h = history()
    h["inventory_history"] = pd.concat([h["inventory_history"], h["inventory_history"].iloc[[0]]])
    with pytest.raises(OnboardingError, match="duplicate date/SKU"):
        run_validate(h)
    h = history()
    h["sales_history"] = h["sales_history"].iloc[0:0]
    with pytest.raises(OnboardingError, match="cannot be empty"):
        run_validate(h)
    h = history()
    h["sales_history"] = h["sales_history"].drop(columns=["units_sold"])
    with pytest.raises(OnboardingError, match="missing columns: units_sold"):
        run_validate(h)
    h = history()
    h["products"] = pd.concat([h["products"], h["products"].iloc[[0]]])
    with pytest.raises(OnboardingError, match="duplicate SKUs"):
        run_validate(h)


def test_a_gap_in_the_snapshots_is_bridged_by_the_movements_of_the_missing_days():
    h = history()
    inv = h["inventory_history"]
    gap_day = "2026-10-10"
    h["inventory_history"] = inv[inv.date != gap_day]                 # a whole day of snapshots is missing
    assert run_validate(h).opening_date == OPEN


# ---------------------------------------------------------------- documents

def pdf_text(data: bytes) -> str:
    import io
    return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(data)).pages)


def test_purchase_order_pdf_shows_the_order_and_a_total_in_the_store_currency():
    order = Order("PO-0007", "S1", D1, D2, "Placed", (
        __import__("app.domain.purchase_orders", fromlist=["OrderLine"]).OrderLine("A", D(12), D(0), D("2.50"), 6),))
    for currency, expected in (("CAD", "CA$30.00"), ("EUR", "\u20ac30.00")):
        text = pdf_text(documents.purchase_order_pdf(order, supplier_name="Supplier One", store_name="My Store",
                                                     currency=currency, item_names={"A": "Almonds"}))
        assert "PO-0007" in text and "Supplier One" in text and "Almonds" in text and f"Total: {expected}" in text
        assert "not received" in text


def test_label_pdf_states_that_the_pos_price_must_match():
    from app.domain.markdowns import MarkdownLabel
    label = MarkdownLabel("M1", D1, "A", "LOT-1", D("3.99"), D("2.99"), D(1))
    text = pdf_text(documents.label_pdf([label] * 13, store_name="S", currency="CAD", item_names={"A": "Bread"}))
    assert text.count("POS PRICE MUST MATCH") == 13 and "CA$2.99" in text and "Was CA$3.99" in text


def test_sample_invoice_pdf_needs_lines():
    with pytest.raises(ValueError, match="must have lines"):
        documents.sample_invoice_pdf([], supplier_name="x", supplier_id="S", invoice_no="1", invoice_date="2026-10-23")


# ---------------------------------------------------------------- ledger additions of step 1.8

def test_a_source_reference_can_be_posted_only_once_until_it_is_reversed():
    led = Ledger()
    led.post_opening("A", OPEN, 0)
    first = led.post("A", D1, "receipt", 5, source_type="invoice", source_ref="L1")
    with pytest.raises(LedgerError, match="already posted"):
        led.post("A", D1, "receipt", 5, source_type="invoice", source_ref="L1")
    led.post("A", D1, "receipt", 5, source_type="manual", source_ref="L1")         # another source type is a different key
    led.reverse(first.entry_id, reason="x")
    led.post("A", D1, "receipt", 5, source_type="invoice", source_ref="L1")           # freed by the reversal
    with pytest.raises(LedgerError, match="twice in one posting"):
        led.post_many([dict(sku="A", on=D1, kind="receipt", units=1, source_type="invoice", source_ref="L2")] * 2)
    assert led.balance("A") == D(10)


def test_the_opening_day_can_only_be_corrected_by_a_count():
    led = Ledger()
    led.post_opening("A", OPEN, 10)
    for kind in ("sale", "receipt", "waste"):
        with pytest.raises(LedgerError, match="after the opening balance day"):
            led.post("A", OPEN, kind, 1, source_type="manual")
    led.record_count("A", OPEN, 9)
    assert led.balance("A") == D(9)


def test_bulk_history_is_atomic_and_never_changes_stock():
    led = Ledger()
    led.post_opening("A", OPEN, 10)
    led.post_history_many([dict(sku="A", on=OPEN - timedelta(days=n), kind="sale", units=2, unit_price="3.00") for n in range(1, 4)])
    assert led.balance("A") == D(10) and len([e for e in led.entries if not e.affects_stock]) == 3
    before = led.entries
    with pytest.raises(LedgerError, match="on or before the opening"):
        led.post_history_many([dict(sku="A", on=OPEN - timedelta(days=5), kind="sale", units=1),
                               dict(sku="A", on=D1, kind="sale", units=1)])
    assert led.entries == before
