"""Contract tests for the repository interfaces (app/services/ports.py).

They run through `Repositories`, never the concrete classes, so Phase 2's PostgreSQL
repositories only have to be added to FACTORIES to prove they behave the same.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pandas as pd
import pytest

from app.domain.catalog import Product, validate_policy
from app.domain.invoice_text import ParsedLine
from app.domain.lots import Lot
from app.domain.store_settings import StoreSettings
from app.services import ports
from app.services.ports import Repositories
from app.services.store import Store
from app.synthetic import dataset

D = Decimal
OPEN = date(2026, 10, 22)
D1 = OPEN + timedelta(days=1)
FACTORIES = [Repositories.in_memory]                    # Phase 2 adds the PostgreSQL factory here


@pytest.fixture(params=FACTORIES, ids=lambda f: f.__qualname__)
def repos(request):
    return request.param()


def test_every_repository_satisfies_its_port(repos):
    pairs = [(repos.catalog, ports.CatalogPort), (repos.ledger, ports.LedgerPort), (repos.lots, ports.LotsPort),
             (repos.costs, ports.ValueHistoryPort), (repos.prices, ports.ValueHistoryPort), (repos.orders, ports.OrdersPort),
             (repos.invoices, ports.InvoicesPort), (repos.quarantine, ports.QuarantinePort), (repos.markdowns, ports.MarkdownsPort)]
    for repo, port in pairs:
        assert isinstance(repo, port), (type(repo).__name__, port.__name__)


def test_ledger_contract(repos):
    led = repos.ledger
    led.post_opening("A", OPEN, 10)
    receipt = led.post("A", D1, "receipt", 5, source_type="invoice", source_ref="L1", lot_id="LOT-1")
    sale_summary = led.import_batch("B1", "sale", [(D1, "A", 3, "2.00")])
    assert sale_summary["created"] == 1 and led.balance("A") == D(12)
    assert led.effective("daily_import:2026-10-23:A:sale").delta == D("-3.000")
    assert led.live_entries("A", D1, source_type="invoice") == [receipt]
    assert led.lot_links() == [(receipt.entry_id, "LOT-1", D("5.000"))]
    led.record_count("A", D1, 11)
    assert len(led.counts) == 1 and led.balance("A", as_of=D1) == D(11)
    reversal = led.reverse(receipt.entry_id, reason="x")
    assert reversal.reverses == receipt.entry_id and receipt.entry_id in led.reversed_ids() and led.lot_links() == []
    before = led.entries
    with pytest.raises(ValueError):
        led.post("A", D1, "sale", 999, source_type="manual")             # negative stock
    assert led.entries == before
    with pytest.raises(Exception):
        led.entries[0].delta = D(1)                                      # immutable


def test_lots_contract(repos):
    lot = repos.lots.add(Lot("L1", "A", OPEN, D1 + timedelta(days=5), D(5), None, "manual", None, 7))
    undated = repos.lots.add(Lot("L2", "A", OPEN, None, D(2), D("1.50"), "manual", None, 8))
    assert [l.lot_id for l in repos.lots.lots("A")] == ["L1", "L2"] and repos.lots.undated() == [undated]
    assert list(repos.lots.to_frame().columns) == ["lot_id", "sku", "received_date", "best_before", "starting_units", "source_ref"]
    assert list(repos.lots.to_frame().lot_id) == ["L1"]                  # only dated lots feed the expiry logic
    assert repos.lots.exceptions()[0]["kind"] == "undated_lot" and repos.lots.live_for_entry(7) == [lot]
    repos.lots.date_lot("L2", D1 + timedelta(days=9), by="o")
    repos.lots.void_for_entry(7, "superseded")
    assert [l.lot_id for l in repos.lots.lots()] == ["L2"] and repos.lots.get("L1").status == "voided"


def test_value_history_contract(repos):
    for book in (repos.costs, repos.prices):
        first = book.set("A", "4.00", effective_on=OPEN, source_type="manual", actor="o", ledger_entry_id=3)
        assert book.set("A", "4.00", effective_on=D1, source_type="manual", actor="o") is None
        book.set("A", "5.00", effective_on=D1, source_type="manual", actor="o")
        assert book.current("A") == D("5.0000") and book.as_of("A", OPEN) == D("4.0000") and len(book.history("A")) == 2
        assert book.revert_for_entry(3, actor="o", reason="x")[0].reverts == first.event_id
        assert book.missing(["A", "Z"]) == ["Z"] and book.current_values() == {"A": D("5.0000")}
        assert book.seed({"B": "1.00"}, on=OPEN, actor="o") == 1


def test_orders_contract(repos):
    order = repos.orders.create_draft("S1", [{"sku": "A", "order_units": 12, "case_pack": 6, "unit_cost": "2.00"}], D1, D1, ["S1"])
    placed = repos.orders.place(order.order_id, 0)
    assert placed.status == "Placed" and repos.orders.open_orders("S1") == [placed]
    orders, lines = repos.orders.frames()
    assert list(orders.columns) == ["order_id", "supplier_id", "created_date", "delivery_date", "status", "notes"]
    assert list(lines.columns) == ["order_id", "sku", "qty_ordered", "qty_received", "unit_cost", "case_pack"]
    assert repos.orders.to_receiving(order.order_id).status == "Placed"
    with pytest.raises(ValueError):
        repos.orders.cancel(order.order_id)


def test_invoices_contract(repos):
    invoice = repos.invoices.add_pending([ParsedLine(1, "S-A", "Item", D(5), D("2.00"))], supplier_id="S1", invoice_no="1",
                                         invoice_date=D1, source_name="x", known_suppliers=["S1"],
                                         supplier_items={("S1", "S-A"): "A"}, known_skus=["A"])
    assert repos.invoices.pending() == [invoice] and repos.invoices.get(invoice.invoice_id) == invoice
    invoices, lines = repos.invoices.frames()
    assert list(invoices.columns) == ["invoice_id", "supplier_id", "invoice_no", "invoice_date", "source_name", "status", "order_id"]
    assert list(lines.columns) == ["line_id", "invoice_id", "line_no", "supplier_sku", "description", "sku", "qty_billed",
                                   "qty_received", "unit_cost", "best_before", "match_note"]
    assert repos.invoices.mark_posted(invoice.invoice_id, None).status == "Posted" and repos.invoices.pending() == []


def test_quarantine_contract(repos):
    repos.ledger.post_opening("A", OPEN, 10)
    item = repos.quarantine.add_unknown_sale(D1, "X", 2, "3.00")
    assert repos.quarantine.open_items() == [item]
    repos.quarantine.resolve_unknown_sale(item.issue_id, "A", repos.ledger, ["A"])
    assert repos.quarantine.open_items() == [] and repos.ledger.balance("A") == D(8)
    assert list(repos.quarantine.to_frame().columns) == ["issue_id", "issue_type", "source_ref", "sku", "date", "description",
                                                         "reported_qty", "unit_price", "reported_onhand", "status", "resolution"]


def test_catalogue_contract(repos):
    cat = repos.catalog
    cat.add_product(Product("A", "Item A", "Dairy", "", "each", D("5.00"), D("2.00")))
    cat.policies["Dairy"] = validate_policy("Dairy", dict(low_days=3, target_days=6, high_days=12, lead_days=2, target_margin=0.3,
                                                          track_dates=1, silent_zero_days=3, max_markdown_pct=0.35))
    cat.add_supplier("S1", "One", "Wholesale", "0", "1", "10:00", 0, 1)
    cat.assign_supplier_item("A", "S1", "S1-A", 6)
    assert list(cat.products_frame().columns) == ["sku", "item_name", "category", "barcode", "unit", "unit_price", "unit_cost",
                                                  "price_sensitive", "tax_class"]
    assert list(cat.suppliers_frame().columns) == ["supplier_id", "supplier_name", "supplier_type", "order_weekdays",
                                                   "delivery_weekdays", "order_cutoff", "minimum_order", "lead_days"]
    assert list(cat.supplier_items_frame().columns) == ["supplier_id", "supplier_sku", "sku", "case_pack", "last_case_cost", "preferred"]
    assert cat.tracks_dates() == {"A": True} and cat.supplier_item_map() == {("S1", "S1-A"): "A"}


def test_a_whole_store_runs_on_any_repository_implementation(repos):
    settings = StoreSettings("America/Toronto", "CAD")
    clock = settings.clock(lambda: datetime(2026, 10, 23, 14, 0, tzinfo=timezone.utc))
    store = Store.onboard(settings, dataset(date(2026, 10, 23)), clock=clock, repos=repos)
    report = store.analyze()
    assert len(report["skus"]) == 50 and report["summary"]["pending_invoices"] == 4
