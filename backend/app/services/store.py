"""The Store service: V2's store behaviour as use cases over repository interfaces (step 1.8).

Every operation here is the V2 behaviour the original 23 tests describe, rebuilt from the audited
domain modules: exact SKU-set sales days, reconciled receiving, lots on every receipt path, cost
history, the store's own clock, decimal quantities. It knows nothing about SQLite, Streamlit,
HTTP or AI; Phase 2 puts the API and PostgreSQL repositories around it.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Iterable, Mapping

import pandas as pd

from ..domain import dispositions, documents, engine, pricing
from ..domain.catalog import Catalog, Policy, Product, Supplier, SupplierItem, validate_policy
from ..domain.invoice_text import ParsedLine, read_invoice_file
from ..domain.legacy_names import pick
from ..domain.lots import Lot
from ..domain.onboarding import validate_history
from ..domain.receipts_import import ReceiptsImportResult, post_daily_receipts
from ..domain.receiving import Invoice, InvoiceLine, PostResult, Tolerances, post_invoice as receive_invoice
from ..domain.sales_import import LISTED_ONLY, DailySalesImporter, ImportResult
from ..domain.store_clock import StoreClock
from ..domain.store_settings import StoreSettings
from ..synthetic.config import CATEGORIES
from .engine_input import engine_store
from .ports import Repositories


class StoreError(ValueError):
    pass


class ReceivingBlocked(StoreError):
    """The invoice cannot be posted yet; `result` says why (blockers to acknowledge, or errors)."""

    def __init__(self, result: PostResult):
        self.result = result
        reasons = [f.message for f in result.blockers] + list(result.errors)
        super().__init__("; ".join(reasons) or "The invoice cannot be posted.")


def _opt_date(value) -> date | None:
    text = "" if value is None else str(value).strip()
    if text in ("", "nan", "NaT", "None"):
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        raise StoreError(f"best_before must be YYYY-MM-DD, got {value!r}") from None


class Store:
    def __init__(self, settings: StoreSettings, repos: Repositories, *, name: str, opening_date: date,
                 clock: StoreClock | None = None) -> None:
        self.settings = settings
        self.repos = repos
        self.name = name
        self.opening_date = opening_date
        self.clock = clock or settings.clock()
        self.sales = DailySalesImporter(repos.ledger, repos.catalog.products.keys(), opening_date, repos.quarantine)

    # ================================================================ onboarding
    @classmethod
    def onboard(cls, settings: StoreSettings, history: Mapping[str, pd.DataFrame], *, name: str = "My store",
                clock: StoreClock | None = None, repos: Repositories | None = None, actor: str = "onboarding") -> "Store":
        """Create a store from history files. Everything is validated first; a failure creates nothing."""
        repos = repos or Repositories.in_memory()
        for required in ("sales_history", "purchases_history", "inventory_history"):
            if required not in history:
                raise StoreError(f"Missing historical file: {required}.")
        plan = validate_history(history["sales_history"], history["purchases_history"], history["inventory_history"],
                                history.get("products"))
        catalog: Catalog = repos.catalog
        for row in plan.products.itertuples(index=False):
            cost = None if pd.isna(row.unit_cost) else Decimal(str(row.unit_cost))
            catalog.add_product(Product(str(row.sku), str(row.item_name), str(row.category),
                                        str(row.barcode) if pd.notna(row.barcode) else "", str(row.unit),
                                        Decimal(str(row.unit_price)), cost, int(row.price_sensitive), str(row.tax_class)))
        categories = sorted({p.category for p in catalog.products.values()})
        provided = history.get("category_policies")
        if provided is None:
            defaults = {c[0]: c for c in CATEGORIES}
            rows = []
            for cat in categories:
                base = defaults.get(cat, (cat, 7, 14, 35, 2, 0.38, 0))
                rows.append({"category": cat, "low_days": base[1], "target_days": base[2], "high_days": base[3],
                             "lead_days": base[4], "target_margin": base[5], "track_dates": base[6],
                             "silent_zero_days": 3, "max_markdown_pct": 0.35 if base[6] else 0.20})
            provided = pd.DataFrame(rows)
        for row in provided.to_dict("records"):
            catalog.policies[str(row["category"])] = validate_policy(str(row["category"]), row)
        if set(categories) - set(catalog.policies):
            raise StoreError("Policy missing for one or more categories.")
        for row in (history.get("suppliers") if history.get("suppliers") is not None else pd.DataFrame()).to_dict("records"):
            catalog.add_supplier(row["supplier_id"], row["supplier_name"], row["supplier_type"], row["order_weekdays"],
                                 row["delivery_weekdays"], row["order_cutoff"], pick(row, "minimum_order"), row["lead_days"])
        items = history.get("supplier_items")
        if items is not None:
            unknown = set(items.sku) - set(catalog.products)
            if unknown:
                raise StoreError("Supplier item mapping includes unknown SKUs.")
            for row in items.to_dict("records"):
                cost = pick(row, "last_case_cost")
                catalog.supplier_items.append(SupplierItem(
                    str(row["supplier_id"]), str(row["supplier_sku"]), str(row["sku"]), int(row["case_pack"]),
                    None if cost is None or pd.isna(cost) else Decimal(str(cost)), int(row["preferred"])))
        ledger = repos.ledger
        for sku, units in plan.opening.items():
            ledger.post_opening(sku, plan.opening_date, units)
        ledger.post_history_many(
            [dict(sku=sku, on=day, kind="sale", units=units, unit_price=price) for day, sku, units, price in plan.sales]
            + [dict(sku=sku, on=day, kind="receipt", units=units, unit_cost=cost) for day, sku, units, cost in plan.receipts])
        repos.costs.seed({p.sku: p.unit_cost for p in catalog.products.values()}, on=plan.opening_date, actor=actor)
        repos.prices.seed({p.sku: p.unit_price for p in catalog.products.values()}, on=plan.opening_date, actor=actor)
        lots = history.get("opening_lots")
        if lots is not None and len(lots):
            unknown = set(lots.sku) - set(catalog.products)
            if unknown:
                raise StoreError("Opening lot includes an unknown SKU.")
            for sku, group in lots.groupby("sku"):
                if Decimal(str(group.starting_units.sum())) > plan.opening[str(sku)]:
                    raise StoreError(f"Lot balance exceeds stock for {sku}.")
            for row in lots.to_dict("records"):
                repos.lots.add(Lot(str(row["lot_id"]), str(row["sku"]), date.fromisoformat(str(row["received_date"])[:10]),
                                   date.fromisoformat(str(row["best_before"])[:10]), Decimal(str(row["starting_units"])),
                                   None, "opening", str(row.get("source_ref", "")), None))
        issues = history.get("data_quality_examples")
        if issues is not None and len(issues):
            repos.quarantine.load_rows(issues)
        store = cls(settings, repos, name=name, opening_date=plan.opening_date, clock=clock)
        demo = history.get("invoice_lines_example")
        if demo is not None and len(demo):
            store.import_invoice_frame(demo, source="Bundled demonstration invoice")
        return store

    # ================================================================ daily files and invoices
    def import_daily_sales(self, rows: Iterable[Mapping], *, batch_id: str, mode: str = LISTED_ONLY) -> ImportResult:
        return self.sales.post_file(batch_id, rows, store_today=self.clock.today(), mode=mode)

    def import_daily_receipts(self, rows: Iterable[Mapping], *, batch_id: str, actor: str) -> ReceiptsImportResult:
        return post_daily_receipts(self.repos.ledger, self.repos.lots, rows, catalog=self.repos.catalog.tracks_dates(),
                                   opening_date=self.opening_date, store_today=self.clock.today(), batch_id=batch_id,
                                   costs=self.repos.costs, actor=actor)

    def import_invoice_frame(self, frame: pd.DataFrame, *, source: str = "Uploaded invoice") -> int:
        count = 0
        for (supplier_id, invoice_no), part in frame.groupby(["supplier_id", "invoice_no"], sort=False):
            dates = {str(d)[:10] for d in part.invoice_date}
            if len(dates) != 1:
                raise StoreError("Invoice lines have inconsistent dates.")
            lines = []
            for n, row in enumerate(part.to_dict("records"), start=1):
                received = row.get("qty_received")
                lines.append(ParsedLine(int(row.get("line_no", n)), str(row["supplier_sku"]).strip(), str(row["description"]),
                                        Decimal(str(row["qty_billed"])), Decimal(str(pick(row, "unit_cost"))),
                                        None if received is None or pd.isna(received) else Decimal(str(received)),
                                        _opt_date(row.get("best_before")), str(row.get("sku") or "").strip() or None))
            self.repos.invoices.add_pending(
                lines, supplier_id=str(supplier_id), invoice_no=str(invoice_no), invoice_date=date.fromisoformat(dates.pop()),
                source_name=source, known_suppliers=self.repos.catalog.suppliers, supplier_items=self.repos.catalog.supplier_item_map(),
                known_skus=self.repos.catalog.products)
            count += len(lines)
        return count

    def import_invoice_file(self, data: bytes, filename: str, *, supplier_id: str, invoice_no: str, invoice_date: date):
        parsed = read_invoice_file(data, filename)
        return self.repos.invoices.add_pending(
            parsed.lines, supplier_id=supplier_id, invoice_no=invoice_no, invoice_date=invoice_date, source_name=filename,
            known_suppliers=self.repos.catalog.suppliers, supplier_items=self.repos.catalog.supplier_item_map(),
            known_skus=self.repos.catalog.products)

    def post_invoice(self, invoice_id: str, confirmed: Iterable[Mapping], *, actor: str, order_id: str | None = None,
                     acknowledged: Iterable[tuple[str, str | None]] = (), tolerances: Tolerances = Tolerances()) -> PostResult:
        """Receive the quantities the owner CONFIRMED against the delivery (billed quantities never post)."""
        repos = self.repos
        stored = repos.invoices.get(invoice_id)
        if stored.status != "Pending":
            raise StoreError("Invoice already posted or cancelled.")
        confirmed = list(confirmed)
        originals = {l.line_id: l for l in stored.lines}
        if {str(c["line_id"]) for c in confirmed} != set(originals):
            raise StoreError("Each invoice line must be verified once.")
        mapping = repos.catalog.supplier_item_map()
        lines = []
        for c in confirmed:
            original = originals[str(c["line_id"])]
            sku = str(c["sku"]).strip()
            if sku not in repos.catalog.products:
                raise StoreError(f"Unmatched invoice item: {original.description}. Fix its SKU first.")
            quantity = Decimal(str(c["qty_received"]))
            mapped = mapping.get((stored.supplier_id, original.supplier_sku))
            if quantity > 0 and mapped and mapped != sku:
                raise StoreError(f"Supplier code {original.supplier_sku} already maps to a different SKU; "
                                 "fix it in the product catalog.")
            lines.append(InvoiceLine(original.line_id, sku, original.qty_billed, quantity, Decimal(str(c["unit_cost"])),
                                     original.description, _opt_date(c.get("best_before"))))
        po = None
        if order_id:
            order = repos.orders.get(order_id)
            if order.supplier_id != stored.supplier_id or order.status not in ("Placed", "Partially received"):
                raise StoreError("Choose a placed order from this supplier or leave order blank.")
            po = repos.orders.to_receiving(order_id)
        dated = {sku for sku, tracks in repos.catalog.tracks_dates().items() if tracks}
        invoice = Invoice(stored.invoice_id, stored.supplier_id, stored.invoice_no, stored.invoice_date, tuple(lines))
        result = receive_invoice(repos.ledger, invoice, po, acknowledged=acknowledged, tolerances=tolerances,
                                 dated_skus=dated, lots=repos.lots, costs=repos.costs, actor=actor)
        if not result.ok:
            raise ReceivingBlocked(result)
        for line in lines:                                    # remember supplier codes the owner just confirmed
            if line.qty_received > 0 and (stored.supplier_id, originals[line.line_id].supplier_sku) not in mapping:
                existing = next((i for i in repos.catalog.supplier_items if i.sku == line.sku and i.preferred), None)
                pack = existing.case_pack if existing else 1
                repos.catalog.supplier_items.append(SupplierItem(
                    stored.supplier_id, originals[line.line_id].supplier_sku, line.sku, pack,
                    (line.unit_cost * pack).quantize(Decimal("0.01")), 0))
        if result.po_after is not None:
            repos.orders.apply_receipt(result.po_after)
        repos.invoices.mark_posted(invoice_id, order_id)
        return result

    # ================================================================ counts, quarantine, disposals
    def record_count(self, sku: str, counted, *, actor: str, issue_id: str | None = None):
        day = self.clock.today()
        if sku not in self.repos.catalog.products:
            raise StoreError("Unknown SKU.")
        if issue_id:
            return self.repos.quarantine.resolve_count(issue_id, counted, self.repos.ledger, day)
        return self.repos.ledger.record_count(sku, day, counted)

    def resolve_quarantine(self, issue_id: str, action: str, *, sku: str | None = None, verified_count=None) -> str:
        q = self.repos.quarantine
        if action == "map":
            return q.resolve_unknown_sale(issue_id, sku, self.repos.ledger, self.repos.catalog.products)
        if action == "exclude":
            return q.exclude(issue_id)
        if action == "count":
            count = q.resolve_count(issue_id, verified_count, self.repos.ledger, self.clock.today())
            return f"Counted {count.counted} units"
        raise StoreError("Use an available resolution for this issue.")

    def dispose(self, sku: str, units, kind: str, *, unit_price=None, lot_id: str | None = None):
        if sku not in self.repos.catalog.products:
            raise StoreError("Unknown product.")
        return dispositions.dispose(self.repos.ledger, self.repos.lots, sku=sku, units=units, kind=kind,
                                    on=self.clock.today(), unit_price=unit_price, lot_id=lot_id)

    # ================================================================ catalogue, prices, costs
    def set_price(self, sku: str, new_price, *, actor: str, note: str = "", approved_by: str | None = None):
        if sku not in self.repos.catalog.products:
            raise StoreError("Unknown product.")
        return pricing.set_regular_price(self.repos.prices, self.repos.costs, sku, new_price, on=self.clock.today(),
                                         actor=actor, note=note, approved_by=approved_by)

    def set_cost(self, sku: str, cost, *, actor: str, approved_by: str | None = None):
        if sku not in self.repos.catalog.products:
            raise StoreError("Unknown product.")
        return self.repos.costs.set(sku, cost, effective_on=self.clock.today(), source_type="manual", actor=actor,
                                    approved_by=approved_by)

    def prepare_markdown(self, sku: str, lot_id: str | None, discount, qty):
        catalog = self.repos.catalog
        if sku not in catalog.products:
            raise StoreError("Unknown product.")
        price = self.repos.prices.current(sku) or catalog.products[sku].unit_price
        return self.repos.markdowns.prepare(sku=sku, lot_id=lot_id, discount=discount, qty=qty, on=self.clock.today(),
                                            current_price=price, max_markdown_pct=catalog.policies[catalog.products[sku].category].max_markdown_pct,
                                            lots=self.repos.lots)

    # ================================================================ purchase orders
    def create_order(self, supplier_id: str, lines: Iterable[Mapping], delivery_on: date | None = None):
        today = self.clock.today()
        return self.repos.orders.create_draft(supplier_id, lines, delivery_on or today, today, self.repos.catalog.suppliers)

    def place_order(self, order_id: str):
        order = self.repos.orders.get(order_id)
        supplier = self.repos.catalog.suppliers[order.supplier_id]
        return self.repos.orders.place(order_id, supplier.minimum_order)

    # ================================================================ analysis and documents
    def balances(self) -> dict[str, Decimal]:
        return self.repos.ledger.balances()

    def engine_store(self) -> dict:
        return engine_store(self.repos, opening_date=self.opening_date, store_name=self.name,
                            last_complete_sales_day=self.sales.last_complete_sales_day)

    def analyze(self) -> dict:
        return engine.analyze_now(self.engine_store(), self.clock)

    def purchase_order_pdf(self, order_id: str) -> bytes:
        order = self.repos.orders.get(order_id)
        names = {p.sku: p.item_name for p in self.repos.catalog.products.values()}
        return documents.purchase_order_pdf(order, supplier_name=self.repos.catalog.suppliers[order.supplier_id].supplier_name,
                                            store_name=self.name, currency=self.settings.currency, item_names=names)

    def label_pdf(self) -> bytes:
        names = {p.sku: p.item_name for p in self.repos.catalog.products.values()}
        return documents.label_pdf(self.repos.markdowns.labels, store_name=self.name, currency=self.settings.currency,
                                   item_names=names)
