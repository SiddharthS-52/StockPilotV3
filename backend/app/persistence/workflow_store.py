"""The approval workflow on PostgreSQL (plan step 3.2): drafts, policy checks, approval, and execution that happens once.

Every move goes through `transition`, which locks the item's row, asks the domain state machine whether the move is allowed, re-runs the
policy checks where the decision depends on them, writes the new state, and records who did what (an event row and an audit row, both with
before and after). Approving a purchase order also places it, in the same transaction, guarded by the row lock, the state check and a
unique index: approving twice is one order. A failed placement is a visible `failed` state that can be retried, not a lost approval.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Callable, Iterable

import psycopg
from psycopg.types.json import Jsonb

from ..domain.cost_history import CostBook
from ..domain.order_policy import BLOCKER, Draft, Line, Policy, check_purchase_order
from ..domain.permissions import Role
from ..domain.purchase_orders import OrderBook, OrderError
from ..domain.store_clock import StoreClock
from ..domain.workflow import InvalidTransition, State, next_state
from ..observability import report_exception
from ..observability.logs import event, get_logger
from .db import tenant_tx
from .engine_loader import _events

log = get_logger("workflow")
OPEN_STATES = (State.DRAFT.value, State.PENDING.value, State.APPROVED.value, State.FAILED.value)
MAX_LINES = 500


class WorkflowError(Exception):
    """The request cannot be done as asked (nothing changed). `status` is the HTTP status the API answers with."""
    status = 422


class NotFound(WorkflowError):
    status = 404


class Conflict(WorkflowError):
    status = 409


class Forbidden(WorkflowError):
    status = 403


class PolicyBlocked(WorkflowError):
    status = 422

    def __init__(self, findings: list[dict]):
        self.findings = findings
        super().__init__("the order does not pass the policy checks: " + "; ".join(f["message"] for f in findings if f["severity"] == BLOCKER))


@dataclass(frozen=True)
class WorkflowContext:
    tenant_id: str
    store_id: str
    user_id: str
    role: Role
    request_id: str | None = None


# ---------------------------------------------------------------- small helpers

def _today(conn, ctx, now_fn) -> date:
    store = conn.execute("SELECT timezone, day_starts_at FROM stores WHERE id = %s", (ctx.store_id,)).fetchone()
    return StoreClock.from_config({"timezone": store["timezone"], "day_starts_at": store["day_starts_at"].strftime("%H:%M")}, now_fn).today()


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _draft(payload: dict) -> Draft:
    return Draft(payload["supplier_id"], date.fromisoformat(payload["delivery_on"]),
                 tuple(Line(l["sku"], Decimal(str(l["units"])), int(l["case_pack"]), _dec(l.get("unit_cost"))) for l in payload["lines"]))


def _number(value: Decimal | None):
    if value is None:
        return None
    return int(value) if value == value.to_integral_value() else float(value)


def item_dict(row, events=None) -> dict:
    out = {"id": str(row["id"]), "kind": row["kind"], "state": row["state"], "title": row["title"], "payload": row["payload"], "total_value": float(row["total_value"]),
           "findings": row["findings"], "source": row["source"], "version": row["version"], "created_by": str(row["created_by"]), "created_at": row["created_at"].isoformat(),
           "submitted_by": str(row["submitted_by"]) if row["submitted_by"] else None, "submitted_at": row["submitted_at"].isoformat() if row["submitted_at"] else None,
           "decided_by": str(row["decided_by"]) if row["decided_by"] else None, "decided_role": row["decided_role"],
           "decided_at": row["decided_at"].isoformat() if row["decided_at"] else None, "decision_note": row["decision_note"],
           "executed_at": row["executed_at"].isoformat() if row["executed_at"] else None, "result": row["result"], "error": row["error"]}
    if events is not None:
        out["events"] = [{"id": e["id"], "action": e["action"], "from_state": e["from_state"], "to_state": e["to_state"], "actor_user_id": str(e["actor_user_id"]) if e["actor_user_id"] else None,
                          "actor_role": e["actor_role"], "note": e["note"], "before": e["before_json"], "after": e["after_json"], "request_id": e["request_id"], "at": e["at"].isoformat()}
                         for e in events]
    return out


def _record(conn, ctx: WorkflowContext, item_id, action: str, from_state: str | None, to_state: str, *, note: str = "", before=None, after=None) -> None:
    conn.execute("INSERT INTO workflow_events (tenant_id, store_id, item_id, action, from_state, to_state, actor_user_id, actor_role, note, before_json, after_json, request_id) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (ctx.tenant_id, ctx.store_id, item_id, action, from_state, to_state, ctx.user_id, ctx.role.value, note,
                  Jsonb(before) if before is not None else None, Jsonb(after) if after is not None else None, ctx.request_id))
    conn.execute("INSERT INTO audit_events (tenant_id, store_id, actor_user_id, action, entity_type, entity_id, before_json, after_json, request_id) "
                 "VALUES (%s,%s,%s,%s,'workflow_item',%s,%s,%s,%s)",
                 (ctx.tenant_id, ctx.store_id, ctx.user_id, f"workflow.{action}", str(item_id), Jsonb(before) if before is not None else None,
                  Jsonb(after) if after is not None else None, ctx.request_id))
    event(log, logging.INFO, "workflow " + action, item_id=str(item_id), from_state=from_state, to_state=to_state, actor_role=ctx.role.value)


def get_policy(conn, ctx) -> dict:
    row = conn.execute("SELECT weekly_budget, owner_approval_above, updated_by, updated_at FROM workflow_policies WHERE store_id = %s", (ctx.store_id,)).fetchone()
    return {"weekly_budget": float(row["weekly_budget"]) if row and row["weekly_budget"] is not None else None,
            "owner_approval_above": float(row["owner_approval_above"]) if row and row["owner_approval_above"] is not None else None,
            "updated_by": str(row["updated_by"]) if row and row["updated_by"] else None, "updated_at": row["updated_at"].isoformat() if row else None}


def set_policy(conn, ctx: WorkflowContext, *, weekly_budget, owner_approval_above) -> dict:
    for name, value in (("weekly_budget", weekly_budget), ("owner_approval_above", owner_approval_above)):
        if value is not None and Decimal(str(value)) < 0:
            raise WorkflowError(f"{name} cannot be negative")
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        before = get_policy(conn, ctx)
        conn.execute("INSERT INTO workflow_policies (tenant_id, store_id, weekly_budget, owner_approval_above, updated_by) VALUES (%s,%s,%s,%s,%s) "
                     "ON CONFLICT (tenant_id, store_id) DO UPDATE SET weekly_budget = EXCLUDED.weekly_budget, owner_approval_above = EXCLUDED.owner_approval_above, "
                     "updated_by = EXCLUDED.updated_by, updated_at = now()", (ctx.tenant_id, ctx.store_id, weekly_budget, owner_approval_above, ctx.user_id))
        after = get_policy(conn, ctx)
        conn.execute("INSERT INTO audit_events (tenant_id, store_id, actor_user_id, action, entity_type, entity_id, before_json, after_json, request_id) "
                     "VALUES (%s,%s,%s,'workflow.policy','workflow_policy',%s,%s,%s,%s)",
                     (ctx.tenant_id, ctx.store_id, ctx.user_id, ctx.store_id, Jsonb(before), Jsonb(after), ctx.request_id))
    return after


# ---------------------------------------------------------------- the checks

def run_checks(conn, ctx, payload: dict, item_id, today: date) -> tuple[list[dict], Decimal]:
    """Policy findings for a purchase-order payload, with today's facts (supplier, mapping, costs, what is already committed this week)."""
    draft = _draft(payload)
    supplier = conn.execute("SELECT minimum_order FROM suppliers WHERE store_id = %s AND supplier_id = %s", (ctx.store_id, draft.supplier_id)).fetchone()
    skus = [l.sku for l in draft.lines]
    supplied = {r["sku"]: r["case_pack"] for r in conn.execute("SELECT sku, case_pack FROM supplier_items WHERE store_id = %s AND supplier_id = %s AND sku = ANY(%s)",
                                                               (ctx.store_id, draft.supplier_id, skus)).fetchall()}
    costs = CostBook.from_events([e for e in _events(conn, ctx.store_id, "unit_cost") if e.sku in set(skus)]).current_values()
    spend = conn.execute("SELECT COALESCE(sum(l.qty_ordered * l.unit_cost), 0) AS s FROM purchase_orders o JOIN purchase_order_lines l "
                         "ON l.tenant_id = o.tenant_id AND l.store_id = o.store_id AND l.order_id = o.order_id "
                         "WHERE o.store_id = %s AND o.status <> 'Cancelled' AND o.created_on >= %s", (ctx.store_id, today.fromordinal(today.toordinal() - 6))).fetchone()["s"]
    others = conn.execute("SELECT count(*) AS n FROM workflow_items WHERE store_id = %s AND state = 'pending_approval' AND payload->>'supplier_id' = %s AND id <> %s",
                          (ctx.store_id, draft.supplier_id, item_id)).fetchone()["n"]
    policy_row = get_policy(conn, ctx)
    policy = Policy(_dec(policy_row["weekly_budget"]), _dec(policy_row["owner_approval_above"]))
    findings = check_purchase_order(draft, supplier_minimum=supplier["minimum_order"] if supplier else None, supplier_exists=supplier is not None, supplied=supplied,
                                    current_costs=costs, today=today, week_spend=spend, policy=policy, other_open_orders=others)
    return [f.as_dict() for f in findings], draft.total


# ---------------------------------------------------------------- creating and editing drafts

def _normalise_lines(conn, ctx, supplier_id: str, lines: Iterable[dict]) -> list[dict]:
    lines = list(lines)
    if not lines or len(lines) > MAX_LINES:
        raise WorkflowError(f"an order needs between 1 and {MAX_LINES} lines")
    skus = [str(l.get("sku", "")).strip() for l in lines]
    products = {r["sku"]: r for r in conn.execute("SELECT sku, item_name, unit_cost FROM products WHERE store_id = %s AND sku = ANY(%s)", (ctx.store_id, skus)).fetchall()}
    unknown = sorted(set(skus) - set(products))
    if unknown:
        raise WorkflowError(f"unknown products: {', '.join(unknown[:5])}")
    mapping = {r["sku"]: r["case_pack"] for r in conn.execute("SELECT sku, case_pack FROM supplier_items WHERE store_id = %s AND supplier_id = %s AND sku = ANY(%s)",
                                                              (ctx.store_id, supplier_id, skus)).fetchall()}
    costs = CostBook.from_events([e for e in _events(conn, ctx.store_id, "unit_cost") if e.sku in set(skus)]).current_values()
    out = []
    for raw, sku in zip(lines, skus):
        try:
            units = Decimal(str(raw.get("units")))
        except Exception:
            raise WorkflowError(f"{sku}: units must be a number") from None
        cost = _dec(raw.get("unit_cost")) if raw.get("unit_cost") is not None else (costs.get(sku) or _dec(products[sku]["unit_cost"]))
        out.append({"sku": sku, "item_name": products[sku]["item_name"], "units": _number(units), "case_pack": int(raw.get("case_pack") or mapping.get(sku, 1)),
                    "unit_cost": _number(cost)})
    return out


def _payload(supplier_id: str, delivery_on: date, lines: list[dict], notes: str) -> dict:
    return {"supplier_id": supplier_id, "delivery_on": delivery_on.isoformat(), "lines": lines, "notes": notes}


def _title(conn, ctx, payload: dict, total: Decimal) -> str:
    name = conn.execute("SELECT supplier_name FROM suppliers WHERE store_id = %s AND supplier_id = %s", (ctx.store_id, payload["supplier_id"])).fetchone()
    return f"Order from {name['supplier_name'] if name else payload['supplier_id']}: {len(payload['lines'])} lines, {total:,.2f}"


def _request_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps({k: payload[k] for k in ("supplier_id", "delivery_on", "lines")}, sort_keys=True, default=str).encode()).hexdigest()


def create_purchase_order(conn, ctx: WorkflowContext, *, supplier_id: str, delivery_on: date, lines: Iterable[dict], notes: str = "", source: dict | None = None,
                          idempotency_key: str | None = None, now_fn: Callable[[], datetime] | None = None) -> tuple[dict, bool]:
    """A new draft. With an idempotency key, the same request again returns the same draft (`created` False); a different one is a conflict."""
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"workflow:{ctx.store_id}",))
        payload = _payload(supplier_id, delivery_on, _normalise_lines(conn, ctx, supplier_id, lines), notes)
        signature = _request_hash(payload)
        if idempotency_key:
            existing = conn.execute("SELECT * FROM workflow_items WHERE store_id = %s AND idempotency_key = %s", (ctx.store_id, idempotency_key)).fetchone()
            if existing:
                if existing["source"].get("request_hash") != signature:
                    raise Conflict("that Idempotency-Key was already used for a different order")
                return item_dict(existing), False
        findings, total = run_checks(conn, ctx, payload, None, _today(conn, ctx, now_fn))
        row = conn.execute("INSERT INTO workflow_items (tenant_id, store_id, kind, title, payload, total_value, findings, source, idempotency_key, created_by, request_id) "
                           "VALUES (%s,%s,'purchase_order',%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                           (ctx.tenant_id, ctx.store_id, _title(conn, ctx, payload, total), Jsonb(payload), total, Jsonb(findings), Jsonb({**(source or {}), "request_hash": signature}),
                            idempotency_key, ctx.user_id, ctx.request_id)).fetchone()
        _record(conn, ctx, row["id"], "create", None, State.DRAFT.value, after={"state": "draft", "payload": payload})
    return item_dict(row), True


def create_from_recommendations(conn, ctx: WorkflowContext, recommendation_ids: list[str], now_fn=None) -> dict:
    """One draft per supplier from reorder recommendations. Advice that is already in an open order is skipped, not duplicated."""
    created, skipped = [], []
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"workflow:{ctx.store_id}",))
        rows = conn.execute("SELECT id, run_id, kind, subject_key, supplier_id, payload FROM recommendations WHERE store_id = %s AND id = ANY(%s::uuid[])",
                            (ctx.store_id, recommendation_ids)).fetchall()
        found = {str(r["id"]) for r in rows}
        skipped += [{"recommendation_id": rid, "reason": "no such recommendation"} for rid in recommendation_ids if rid not in found]
        by_supplier: dict[str, list] = {}
        for r in rows:
            if r["kind"] != "reorder":
                skipped.append({"recommendation_id": str(r["id"]), "subject_key": r["subject_key"], "reason": f"only reorder recommendations can become a purchase order (this is {r['kind']})"})
                continue
            taken = conn.execute("SELECT id FROM workflow_items WHERE store_id = %s AND state = ANY(%s) AND source->'subject_keys' ? %s LIMIT 1",
                                 (ctx.store_id, list(OPEN_STATES), r["subject_key"])).fetchone()
            if taken:
                skipped.append({"recommendation_id": str(r["id"]), "subject_key": r["subject_key"], "reason": "already in an open order", "item_id": str(taken["id"])})
                continue
            by_supplier.setdefault(r["supplier_id"], []).append(r)
    for supplier_id, group in sorted(by_supplier.items()):
        days = [date.fromisoformat(g["payload"]["delivery_day"]) for g in group if g["payload"].get("delivery_day")]
        delivery = min(days) if days else _today_for(conn, ctx, now_fn)
        lines = [{"sku": g["payload"]["sku"], "units": g["payload"]["order_units"], "case_pack": g["payload"]["case_pack"], "unit_cost": g["payload"].get("unit_cost")}
                 for g in group]
        item, _ = create_purchase_order(conn, ctx, supplier_id=supplier_id, delivery_on=delivery, lines=lines, now_fn=now_fn,
                                        source={"run_id": str(group[0]["run_id"]), "recommendation_ids": [str(g["id"]) for g in group], "subject_keys": [g["subject_key"] for g in group]})
        created.append(item)
    return {"created": created, "skipped": skipped}


def _today_for(conn, ctx, now_fn) -> date:
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        return _today(conn, ctx, now_fn)


def update_draft(conn, ctx: WorkflowContext, item_id, *, expected_version: int, delivery_on: date | None = None, lines: list[dict] | None = None,
                 notes: str | None = None, now_fn=None) -> dict:
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        row = _lock(conn, ctx, item_id)
        if row["state"] != State.DRAFT.value:
            raise Conflict(f"only a draft can be edited; this item is {row['state']}")
        if row["version"] != expected_version:
            raise Conflict(f"this draft changed since you read it (you saw version {expected_version}, it is now {row['version']})")
        old = row["payload"]
        payload = _payload(old["supplier_id"], delivery_on or date.fromisoformat(old["delivery_on"]),
                           _normalise_lines(conn, ctx, old["supplier_id"], lines) if lines is not None else old["lines"], old.get("notes", "") if notes is None else notes)
        findings, total = run_checks(conn, ctx, payload, row["id"], _today(conn, ctx, now_fn))
        updated = conn.execute("UPDATE workflow_items SET payload = %s, total_value = %s, findings = %s, title = %s, version = version + 1 WHERE id = %s AND store_id = %s RETURNING *",
                               (Jsonb(payload), total, Jsonb(findings), _title(conn, ctx, payload, total), row["id"], ctx.store_id)).fetchone()
        _record(conn, ctx, row["id"], "edit", "draft", "draft", before={"payload": old}, after={"payload": payload})
    return item_dict(updated)


# ---------------------------------------------------------------- moving an item

def _lock(conn, ctx, item_id):
    row = conn.execute("SELECT * FROM workflow_items WHERE store_id = %s AND id = %s FOR UPDATE", (ctx.store_id, item_id)).fetchone()
    if row is None:
        raise NotFound("no such item")
    return row


def _set(conn, row, **changes):
    columns = ", ".join(f"{k} = %s" for k in changes)
    return conn.execute(f"UPDATE workflow_items SET {columns} WHERE id = %s AND store_id = %s RETURNING *",
                        [*(Jsonb(v) if isinstance(v, (dict, list)) else v for v in changes.values()), row["id"], row["store_id"]]).fetchone()


REPLAYS = {"approve": (State.APPROVED, State.EXECUTED, State.FAILED), "reject": (State.REJECTED,), "submit": (State.PENDING,), "cancel": (State.CANCELLED,),
           "retry": (State.EXECUTED,)}


def transition(conn, ctx: WorkflowContext, item_id, action: str, *, note: str = "", now_fn=None) -> tuple[dict, bool]:
    """Move an item. Returns (item, replayed): a repeat of a move that has already happened changes nothing and is reported as a replay."""
    if action in ("reject",) and not note.strip():
        raise WorkflowError("say why the order is rejected")
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        row = _lock(conn, ctx, item_id)
        state = State(row["state"])
        if state in REPLAYS.get(action, ()):
            return item_dict(row), True
        try:
            dest = next_state(state, action)
        except InvalidTransition as exc:
            raise Conflict(str(exc)) from None
        today = _today(conn, ctx, now_fn)
        before = {"state": state.value, "version": row["version"]}

        if action == "submit":
            findings, total = run_checks(conn, ctx, row["payload"], row["id"], today)
            if blockers_of(findings):
                raise PolicyBlocked(findings)
            row = _set(conn, row, state=dest.value, findings=findings, submitted_by=ctx.user_id, submitted_at=_now(conn), request_id=ctx.request_id)
            _record(conn, ctx, row["id"], action, state.value, dest.value, note=note, before=before, after={"state": dest.value, "findings": len(findings)})
        elif action == "withdraw":
            row = _set(conn, row, state=dest.value, submitted_by=None, submitted_at=None)
            _record(conn, ctx, row["id"], action, state.value, dest.value, note=note, before=before, after={"state": dest.value})
        elif action == "cancel":
            row = _set(conn, row, state=dest.value, decision_note=note or row["decision_note"])
            _record(conn, ctx, row["id"], action, state.value, dest.value, note=note, before=before, after={"state": dest.value})
        elif action == "reject":
            row = _set(conn, row, state=dest.value, decided_by=ctx.user_id, decided_role=ctx.role.value, decided_at=_now(conn), decision_note=note)
            _record(conn, ctx, row["id"], action, state.value, dest.value, note=note, before=before, after={"state": dest.value})
        elif action in ("approve", "retry"):
            findings, _ = run_checks(conn, ctx, row["payload"], row["id"], today)
            if blockers_of(findings):
                raise PolicyBlocked(findings)
            policy = get_policy(conn, ctx)
            if policy["owner_approval_above"] is not None and row["total_value"] > Decimal(str(policy["owner_approval_above"])) and ctx.role is not Role.OWNER:
                raise Forbidden(f"orders above {policy['owner_approval_above']:,.2f} must be approved by the owner")
            row = _set(conn, row, state=dest.value, findings=findings, error=None, decided_by=ctx.user_id, decided_role=ctx.role.value, decided_at=_now(conn),
                       decision_note=note or row["decision_note"])
            _record(conn, ctx, row["id"], action, state.value, dest.value, note=note, before=before, after={"state": dest.value, "findings": len(findings)})
            row = _execute(conn, ctx, row, today)
    return item_dict(row), False


def blockers_of(findings: list[dict]) -> list[dict]:
    return [f for f in findings if f["severity"] == BLOCKER]


def _now(conn):
    return conn.execute("SELECT now() AS t").fetchone()["t"]


class ExecutionError(Exception):
    pass


def _execute(conn, ctx: WorkflowContext, row, today: date):
    """Place the approved order. Success: executed. A refusal or failure: failed, with the reason, and the approval stands."""
    try:
        with conn.transaction():                                                  # a savepoint: a failure undoes the placement but not the approval
            result = _place_purchase_order(conn, ctx, row, today)
            done = _set(conn, row, state=State.EXECUTED.value, executed_at=_now(conn), result=result, error=None)
            _record(conn, ctx, row["id"], "execute", State.APPROVED.value, State.EXECUTED.value, before={"state": "approved"}, after={"state": "executed", "result": result})
        return done
    except (ExecutionError, OrderError, psycopg.Error) as exc:
        reason = f"{type(exc).__name__}: {exc}"[:1000] if not isinstance(exc, (ExecutionError, OrderError)) else str(exc)[:1000]
        failed = _set(conn, row, state=State.FAILED.value, error=reason)
        _record(conn, ctx, row["id"], "fail", State.APPROVED.value, State.FAILED.value, note=reason, before={"state": "approved"}, after={"state": "failed", "error": reason})
        if isinstance(exc, psycopg.Error):
            report_exception(exc, item_id=str(row["id"]))
        return failed


def _place_purchase_order(conn, ctx: WorkflowContext, row, today: date) -> dict:
    payload = row["payload"]
    supplier = conn.execute("SELECT minimum_order FROM suppliers WHERE store_id = %s AND supplier_id = %s", (ctx.store_id, payload["supplier_id"])).fetchone()
    if supplier is None:
        raise ExecutionError(f"supplier {payload['supplier_id']} no longer exists")
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"po:{ctx.store_id}",))
    last = conn.execute("SELECT COALESCE(max(substring(order_id from 4)::int), 0) AS n FROM purchase_orders WHERE store_id = %s AND order_id ~ '^PO-[0-9]+$'", (ctx.store_id,)).fetchone()["n"]
    book = OrderBook(id_factory=lambda: f"PO-{last + 1:04d}")
    suppliers = [r["supplier_id"] for r in conn.execute("SELECT supplier_id FROM suppliers WHERE store_id = %s", (ctx.store_id,)).fetchall()]
    order = book.create_draft(payload["supplier_id"], [{"sku": l["sku"], "order_units": l["units"], "case_pack": l["case_pack"], "unit_cost": l["unit_cost"]} for l in payload["lines"]],
                              date.fromisoformat(payload["delivery_on"]), today, suppliers)
    order = book.place(order.order_id, supplier["minimum_order"])                        # the domain's own rules again: whole cases, minimum, costs
    note = f"Approved by {ctx.role.value} (workflow item {row['id']})" + (f": {payload['notes']}" if payload.get("notes") else "")
    conn.execute("INSERT INTO purchase_orders (tenant_id, store_id, order_id, supplier_id, created_on, delivery_on, status, notes, workflow_item_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (ctx.tenant_id, ctx.store_id, order.order_id, order.supplier_id, order.created_on, order.delivery_on, order.status, note, row["id"]))
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO purchase_order_lines (tenant_id, store_id, order_id, sku, qty_ordered, qty_received, unit_cost, case_pack) VALUES (%s,%s,%s,%s,%s,0,%s,%s)",
                        [(ctx.tenant_id, ctx.store_id, order.order_id, l.sku, l.qty_ordered, l.unit_cost, l.case_pack) for l in order.lines])
    return {"order_id": order.order_id, "status": order.status, "total": float(order.subtotal), "lines": len(order.lines)}


# ---------------------------------------------------------------- reading

def get_item(conn, ctx, item_id) -> dict:
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        row = conn.execute("SELECT * FROM workflow_items WHERE store_id = %s AND id = %s", (ctx.store_id, item_id)).fetchone()
        if row is None:
            raise NotFound("no such item")
        events = conn.execute("SELECT * FROM workflow_events WHERE store_id = %s AND item_id = %s ORDER BY id", (ctx.store_id, item_id)).fetchall()
    return item_dict(row, events)


def list_items(conn, ctx, *, state: str | None = None, kind: str | None = None, limit: int = 50, offset: int = 0) -> dict:
    with tenant_tx(conn, ctx.tenant_id, ctx.user_id):
        where, params = "WHERE store_id = %s AND (%s::text IS NULL OR state = %s) AND (%s::text IS NULL OR kind = %s)", (ctx.store_id, state, state, kind, kind)
        rows = conn.execute(f"SELECT * FROM workflow_items {where} ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s", (*params, limit, offset)).fetchall()
        total = conn.execute(f"SELECT count(*) AS n FROM workflow_items {where}", params).fetchone()["n"]
    return {"total": total, "items": [item_dict(r) for r in rows]}
