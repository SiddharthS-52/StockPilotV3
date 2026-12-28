"""Purchase-order / invoice reconciliation and receipt posting (audit fix #2, plan step 1.3).

V2 (`store.py:578-585`) added received units to a purchase order with no cap against what was
ordered, and silently ignored invoice lines for SKUs that were not on the order, even though
their stock was still received. Short shipments were only a warning in the UI and were never
recorded. Here every difference between what was ORDERED, BILLED and PHYSICALLY RECEIVED
becomes a recorded finding, and some findings must be acknowledged by a person before stock
changes (blueprint: "Posting an invoice or receiving stock always requires human approval").

Severities:
  error      cannot post (unmatched SKU, wrong supplier, closed order, bad quantities/cost)
  needs_ack  can post only if the user acknowledges that finding (over-receipt, unordered item,
             large price jump)
  warning    recorded, does not block (short shipment, small price change, no purchase order)
  info       recorded for context (order lines not yet delivered)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Collection, Iterable, Mapping

from .cost_history import CostBook, ValueEvent
from .ledger import Ledger, LedgerError
from .lots import Lot, LotBook

ERROR, NEEDS_ACK, WARNING, INFO = "error", "needs_ack", "warning", "info"
OPEN_STATUSES = ("Placed", "Partially received")
_ORDER = {ERROR: 0, NEEDS_ACK: 1, WARNING: 2, INFO: 3}


def _d(value) -> Decimal:
    return Decimal(str(value))


@dataclass(frozen=True)
class PoLine:
    sku: str
    qty_ordered: Decimal
    qty_received: Decimal          # received on earlier invoices
    unit_cost: Decimal


@dataclass(frozen=True)
class PurchaseOrder:
    order_id: str
    supplier_id: str
    status: str
    lines: tuple[PoLine, ...]


@dataclass(frozen=True)
class InvoiceLine:
    line_id: str
    sku: str | None                # None = not matched to a store SKU yet
    qty_billed: Decimal
    qty_received: Decimal          # what physically arrived, confirmed by the user
    unit_cost: Decimal
    description: str = ""
    best_before: date | None = None


@dataclass(frozen=True)
class Invoice:
    invoice_id: str
    supplier_id: str
    invoice_no: str
    invoice_date: date
    lines: tuple[InvoiceLine, ...]


@dataclass(frozen=True)
class Tolerances:
    over_receipt_pct: Decimal = Decimal("0")     # allowed over-receipt as % of the quantity ordered
    price_variance_pct: Decimal = Decimal("3")   # above this: warning (V2's UI used 3%)
    price_ack_pct: Decimal = Decimal("10")       # above this: needs acknowledgement


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    sku: str | None
    message: str
    line_id: str | None = None
    ordered: Decimal | None = None
    received_before: Decimal | None = None
    receiving: Decimal | None = None
    billed: Decimal | None = None
    value: Decimal | None = None   # money at stake, e.g. value of a short shipment

    @property
    def key(self) -> tuple[str, str | None]:
        return (self.code, self.sku)


@dataclass(frozen=True)
class Reconciliation:
    findings: tuple[Finding, ...]
    status_after: str | None                    # None when there is no purchase order
    outstanding_after: Mapping[str, Decimal]    # still expected on the order after this receipt

    @property
    def errors(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == ERROR)

    @property
    def needs_acknowledgement(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == NEEDS_ACK)

    def can_post(self, acknowledged: Iterable[tuple[str, str | None]] = ()) -> bool:
        ack = set(acknowledged)
        return not self.errors and all(f.key in ack for f in self.needs_acknowledgement)

    def blockers(self, acknowledged: Iterable[tuple[str, str | None]] = ()) -> tuple[Finding, ...]:
        ack = set(acknowledged)
        return self.errors + tuple(f for f in self.needs_acknowledgement if f.key not in ack)


def reconcile(invoice: Invoice, po: PurchaseOrder | None, tolerances: Tolerances = Tolerances(), *,
              known_costs: Mapping[str, Decimal] | None = None, close_short: bool = False,
              dated_skus: Collection[str] = ()) -> Reconciliation:
    """Compare an invoice (billed and received quantities) with the purchase order it fulfils.

    `dated_skus` are the SKUs whose category tracks best-before dates: a received line for one of
    them needs a date that is not before the invoice date (V2 parity, now an explicit finding).
    """
    findings: list[Finding] = []

    def add(code, severity, sku, message, **kw):
        findings.append(Finding(code, severity, sku, message, **kw))

    if po is not None:
        if po.supplier_id != invoice.supplier_id:
            add("SUPPLIER_MISMATCH", ERROR, None,
                f"Order {po.order_id} is for supplier {po.supplier_id}, the invoice is from {invoice.supplier_id}")
        if po.status not in OPEN_STATUSES:
            add("ORDER_NOT_OPEN", ERROR, None, f"Order {po.order_id} is {po.status}; only placed orders can receive stock")
    else:
        add("NO_PURCHASE_ORDER", WARNING, None, "No purchase order is linked, so quantities and prices cannot be checked against one")

    per_sku: dict[str, dict] = {}
    for line in invoice.lines:
        if line.sku is None:
            add("UNMATCHED_ITEM", ERROR, None, f"Invoice line {line.line_id} ({line.description or 'no description'}) "
                "is not matched to a store item", line_id=line.line_id)
            continue
        if line.qty_billed < 0 or line.qty_received < 0:
            add("BAD_QUANTITY", ERROR, line.sku, f"{line.sku}: quantities cannot be negative", line_id=line.line_id)
            continue
        if line.unit_cost <= 0:
            add("BAD_COST", ERROR, line.sku, f"{line.sku}: unit cost must be greater than zero", line_id=line.line_id)
            continue
        if line.sku in dated_skus and line.qty_received > 0:
            if line.best_before is None:
                add("MISSING_BEST_BEFORE", ERROR, line.sku, f"{line.sku}: enter a best-before date for short-life stock",
                    line_id=line.line_id)
            elif line.best_before < invoice.invoice_date:
                add("BEST_BEFORE_BEFORE_RECEIPT", ERROR, line.sku,
                    f"{line.sku}: best-before {line.best_before} predates receipt {invoice.invoice_date}; hold for review",
                    line_id=line.line_id)
        acc = per_sku.setdefault(line.sku, {"billed": Decimal(0), "received": Decimal(0), "lines": 0, "value": Decimal(0)})
        acc["billed"] += line.qty_billed
        acc["received"] += line.qty_received
        acc["value"] += line.qty_billed * line.unit_cost
        acc["lines"] += 1

    po_lines = {l.sku: l for l in po.lines} if po is not None else {}

    for sku, acc in sorted(per_sku.items()):
        billed, received = acc["billed"], acc["received"]
        pol = po_lines.get(sku)
        if acc["lines"] > 1:
            add("DUPLICATE_LINES", INFO, sku, f"{sku} appears on {acc['lines']} invoice lines; quantities were added together")
        if po is not None and pol is None and (received > 0 or billed > 0):
            if received > 0:
                add("UNORDERED_ITEM", NEEDS_ACK, sku, f"{sku} was not on order {po.order_id} but {received} unit(s) were received",
                    receiving=received, billed=billed)
            else:
                add("UNORDERED_ITEM_BILLED", WARNING, sku, f"{sku} was billed ({billed}) but is not on order {po.order_id} and was not received",
                    receiving=received, billed=billed, value=acc["value"])
        if pol is not None:
            total_after = pol.qty_received + received
            allowed = pol.qty_ordered * (1 + tolerances.over_receipt_pct / 100)
            if total_after > allowed:
                add("OVER_RECEIPT", NEEDS_ACK, sku,
                    f"{sku}: {total_after} received in total against {pol.qty_ordered} ordered "
                    f"({total_after - pol.qty_ordered} too many)", ordered=pol.qty_ordered,
                    received_before=pol.qty_received, receiving=received, billed=billed)
        if billed > received:
            add("SHORT_SHIPMENT", WARNING, sku,
                f"{sku}: billed {billed} but only {received} received; possible supplier credit",
                receiving=received, billed=billed,
                value=(billed - received) * (acc["value"] / billed if billed else Decimal(0)))
        elif received > billed:
            add("OVER_DELIVERED_VS_BILLED", WARNING, sku,
                f"{sku}: received {received} but only {billed} billed; expect a further invoice or a credit note",
                receiving=received, billed=billed)

    for line in invoice.lines:
        if line.sku is None or line.unit_cost <= 0:
            continue
        reference = po_lines[line.sku].unit_cost if line.sku in po_lines else (known_costs or {}).get(line.sku)
        if reference is None or reference <= 0:
            continue
        change = (line.unit_cost - reference) / reference * 100
        if abs(change) > tolerances.price_ack_pct:
            add("PRICE_VARIANCE", NEEDS_ACK, line.sku,
                f"{line.sku}: invoice cost {line.unit_cost} vs expected {reference} ({change:+.1f}%)",
                line_id=line.line_id)
        elif abs(change) > tolerances.price_variance_pct:
            add("PRICE_VARIANCE", WARNING, line.sku,
                f"{line.sku}: invoice cost {line.unit_cost} vs expected {reference} ({change:+.1f}%)",
                line_id=line.line_id)

    outstanding: dict[str, Decimal] = {}
    status_after = None
    if po is not None:
        for pol in po.lines:
            got = per_sku.get(pol.sku, {}).get("received", Decimal(0))
            left = max(Decimal(0), pol.qty_ordered - pol.qty_received - got)
            outstanding[pol.sku] = left
            if left > 0 and pol.sku not in per_sku:
                add("NOT_DELIVERED_YET", INFO, pol.sku, f"{pol.sku}: {left} still expected on order {po.order_id}",
                    ordered=pol.qty_ordered, received_before=pol.qty_received)
        open_lines = {s: q for s, q in outstanding.items() if q > 0}
        status_after = "Received" if not open_lines else ("Closed short" if close_short else "Partially received")

    findings.sort(key=lambda f: (_ORDER[f.severity], f.sku or "", f.code))
    return Reconciliation(tuple(findings), status_after, {s: q for s, q in outstanding.items()})


@dataclass
class PostResult:
    ok: bool
    reconciliation: Reconciliation
    blockers: tuple[Finding, ...] = ()
    entry_ids: tuple[int, ...] = ()
    po_after: PurchaseOrder | None = None
    errors: tuple[str, ...] = ()
    cost_events: tuple[ValueEvent, ...] = ()


def post_invoice(ledger: Ledger, invoice: Invoice, po: PurchaseOrder | None, *,
                 acknowledged: Iterable[tuple[str, str | None]] = (), tolerances: Tolerances = Tolerances(),
                 known_costs: Mapping[str, Decimal] | None = None, close_short: bool = False,
                 dated_skus: Collection[str] = (), lots: LotBook | None = None,
                 costs: CostBook | None = None, actor: str = "") -> PostResult:
    """Receive the confirmed quantities into stock, all lines or none.

    Nothing is posted while an error or an unacknowledged `needs_ack` finding remains. Billed
    quantities never change stock; only `qty_received` does.
    """
    if dated_skus and lots is None:
        raise ValueError("a LotBook is required when some SKUs track best-before dates")
    if costs is not None and not actor.strip():
        raise ValueError("an actor is required when product costs are updated")
    if known_costs is None and costs is not None:
        known_costs = costs.current_values()                  # price jumps are judged against the recorded cost
    report = reconcile(invoice, po, tolerances, known_costs=known_costs, close_short=close_short,
                       dated_skus=dated_skus)
    blockers = report.blockers(acknowledged)
    if blockers:
        return PostResult(False, report, blockers)
    received_lines = [l for l in invoice.lines if l.qty_received > 0]
    duplicates = [f"{l.sku} on {invoice.invoice_date}: stock was already received through the daily receipts file. "
                  "Resolve the duplicate before posting this invoice."
                  for l in received_lines
                  if ledger.live_entries(l.sku, invoice.invoice_date, source_type="receipt_import")]
    if duplicates:
        return PostResult(False, report, (), (), None, tuple(duplicates))
    specs = [dict(sku=l.sku, on=invoice.invoice_date, kind="receipt", units=l.qty_received, source_type="invoice",
                  unit_cost=l.unit_cost, batch_id=invoice.invoice_id, source_ref=l.line_id,
                  note=f"Invoice {invoice.invoice_no}, billed {l.qty_billed}")
             for l in received_lines]
    try:
        entries = ledger.post_many(specs) if specs else []
    except LedgerError as exc:
        return PostResult(False, report, (), (), None, (str(exc),))
    for line, entry in zip(received_lines, entries):          # every dated receipt gets its lot
        if line.sku in dated_skus:
            lots.add(Lot(f"LOT-{line.line_id}", line.sku, invoice.invoice_date, line.best_before, line.qty_received,
                         line.unit_cost, "invoice", line.line_id, entry.entry_id))
    cost_events = []
    if costs is not None:                                      # the received cost becomes the product cost, on record
        for line, entry in zip(received_lines, entries):
            event = costs.set(line.sku, line.unit_cost, effective_on=invoice.invoice_date, source_type="invoice",
                              actor=actor, source_ref=line.line_id, ledger_entry_id=entry.entry_id,
                              note=f"Invoice {invoice.invoice_no}")
            if event is not None:
                cost_events.append(event)
    po_after = None
    if po is not None:
        received = {}
        for l in invoice.lines:
            received[l.sku] = received.get(l.sku, Decimal(0)) + l.qty_received
        po_after = PurchaseOrder(po.order_id, po.supplier_id, report.status_after or po.status, tuple(
            PoLine(pl.sku, pl.qty_ordered, pl.qty_received + received.get(pl.sku, Decimal(0)), pl.unit_cost)
            for pl in po.lines))
    return PostResult(True, report, (), tuple(e.entry_id for e in entries), po_after, (), tuple(cost_events))
