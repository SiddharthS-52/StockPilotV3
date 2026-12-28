"""Inventory decision engine (plan step 1.9): V2's `logic.py`, made fast without changing results.

The V2 engine re-filtered whole DataFrames once per SKU, which made it roughly O(n^2.5)
(43 s at 1,000 SKUs). This module produces IDENTICAL outputs, which is proven by
tests/test_engine_equivalence.py against the unmodified V2 code, using:

* one pass of group-bys instead of per-SKU filters,
* dict lookups instead of per-row `DataFrame.loc`,
* a supplier-schedule cache instead of recomputing delivery dates per SKU,
* a date window on movements (only the last 90 days before the last complete sales day, and
  everything after the stock baseline, can influence the result).

Behaviour that is deliberately unchanged for now (fixed in later Phase 1 steps, each with its
own regression test): `CA$` in `money()` and integer units. The server-local `date.today()`
default is gone (step 1.6): the store date and time must be passed in, normally from a
`StoreClock` via `analyze_now`.
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from math import ceil, floor, isfinite

import numpy as np
import pandas as pd

SKU_COLUMNS_SILENT = ['sku', 'item_name', 'category', 'days_without_sales', 'normally_per_day',
                      'recorded_units', 'reason']
ORDER_COLUMNS = ['supplier_id', 'supplier_name', 'supplier_type', 'sku', 'item_name',
                 'category', 'order_units', 'case_pack', 'order_cases', 'unit_cost_cad',
                 'order_cost_cad', 'missing_cost', 'order_day', 'delivery_day',
                 'minimum_order_cad', 'reason']
MARKDOWN_COLUMNS = ['lot_id', 'sku', 'item_name', 'category', 'best_before', 'days_left',
                    'remaining_units', 'estimated_at_risk_units', 'estimated_at_risk_cost',
                    'discount_pct', 'old_price_cad', 'suggested_price_cad',
                    'cost_floor_warning', 'note']
MARGIN_COLUMNS = ['sku', 'item_name', 'category', 'price_sensitive', 'unit_cost_cad',
                  'current_price_cad', 'margin_now_pct', 'target_margin_pct',
                  'suggested_price_cad', 'margin_after_pct', 'monthly_uplift_if_volume_same',
                  'cost_increase_pct', 'note']


def money(value):
    return f'CA${float(value):,.2f}' if value is not None and pd.notna(value) and isfinite(float(value)) else 'Cost missing'


# --------------------------------------------------------------------------- stock

def daily_stock(frame: dict, as_of: date):
    meta = frame['meta']
    cutoff = meta.get('baseline_date')
    if not cutoff:
        raise ValueError('Store not onboarded.')
    p = frame['products'].copy()
    initial = frame['baseline'].set_index('sku')['closing_units'].astype(int)
    moves = frame['movements']
    after = moves[(moves.date > cutoff) & (moves.date <= as_of.isoformat())]
    if len(after):
        signed = after['units'].astype(int).where(after['kind'].isin(['receipt', 'adjustment']),
                                                  -after['units'].astype(int))
        change = after.assign(delta=signed).groupby('sku').delta.sum()
    else:
        change = pd.Series(dtype=int)
    p['current_units'] = (p.sku.map(initial).fillna(0) + p.sku.map(change).fillna(0)).astype(int)
    return p


def _totals(frame: pd.DataFrame, end: date, days: int) -> dict:
    """Units per SKU for rows with end-days < date <= end. `frame` is already kind-filtered."""
    if frame.empty:
        return {}
    start = (end - timedelta(days=days)).isoformat()
    q = frame[(frame.date > start) & (frame.date <= end.isoformat())]
    return q.groupby('sku').units.sum().to_dict() if len(q) else {}


def _preferred_mappings(store):
    m = store['supplier_items']
    if m.empty:
        return pd.DataFrame(columns=['sku', 'supplier_id', 'supplier_sku', 'case_pack', 'preferred'])
    m = m.sort_values(['sku', 'preferred', 'supplier_id'], ascending=[True, False, True])
    return m.drop_duplicates('sku', keep='first')


def _weekdays(value):
    try:
        return set(int(v) for v in str(value).split(',') if v.strip())
    except ValueError:
        return set()


def next_delivery(supplier: dict, category_lead: int, as_of: date, now_hour: int = 9,
                  after_order: date | None = None, now_minute: int = 0):
    """First order date meeting cutoff, followed by first allowed delivery after lead time."""
    orders = _weekdays(supplier['order_weekdays'])
    deliveries = _weekdays(supplier['delivery_weekdays'])
    if not orders or not deliveries:
        return None, None
    cutoff_h = int(str(supplier['order_cutoff']).split(':')[0])
    cutoff_m = int(str(supplier['order_cutoff']).split(':')[1])
    start = as_of if after_order is None else after_order + timedelta(days=1)
    earliest = None
    for jump in range(30):
        d = start + timedelta(days=jump)
        if d.weekday() not in orders:
            continue
        if after_order is None and d == as_of and (now_hour, now_minute) >= (cutoff_h, cutoff_m):
            continue
        earliest = d
        break
    if earliest is None:
        return None, None
    lag = max(int(category_lead), int(supplier['lead_days']))
    first = earliest + timedelta(days=lag)
    for jump in range(30):
        day = first + timedelta(days=jump)
        if day.weekday() in deliveries:
            return earliest, day
    return earliest, None


# --------------------------------------------------------------------------- analysis

def analyze(store: dict, as_of: date, now_hour: int, now_minute: int = 0):
    """`as_of` is the store's business date and `now_hour`/`now_minute` its wall-clock time (supplier
    order cut-offs compare with them). Use `analyze_now` to take both from a StoreClock."""
    baseline = store['meta'].get('baseline_date')
    if not baseline:
        raise ValueError('Store not onboarded.')
    completed = store['meta'].get('last_completed_sales_day', baseline)
    # Unfinished morning/day is not counted as zero sales.
    through = min(date.fromisoformat(completed), as_of)

    # Only these rows can influence any result: receipts/sales within 90 days of `through`
    # and every movement after the stock baseline.
    lower = min(baseline, (through - timedelta(days=90)).isoformat())
    all_moves = store['movements']
    moves = all_moves[all_moves.date > lower] if len(all_moves) else all_moves
    windowed = {**store, 'movements': moves}

    p = daily_stock(windowed, as_of)
    if (p.current_units < 0).any():
        raise ValueError('Accepted inventory ledger has negative on-hand inventory.')

    policies = {cat: row for cat, row in store['policies'].set_index('category').to_dict('index').items()}
    preferred = _preferred_mappings(store)
    pref_supplier = dict(zip(preferred.sku, preferred.supplier_id))
    pref_pack = dict(zip(preferred.sku, preferred.case_pack))
    supplier_info = store['suppliers'].set_index('supplier_id').to_dict('index')

    sales_rows = moves[moves.kind == 'sale'] if len(moves) else moves
    receipt_rows = moves[moves.kind == 'receipt'] if len(moves) else moves
    sales_7 = _totals(sales_rows, through, 7)
    sales_28 = _totals(sales_rows, through, 28)
    sales_14 = _totals(sales_rows, through, 14)
    receipts_14 = _totals(receipt_rows, through, 14)

    # Latest supplier cost before/after the comparison windows (last row in ledger order wins).
    earlier_cutoff = (through - timedelta(days=90)).isoformat()
    older_last, latest_last = {}, {}
    if len(receipt_rows):
        recent_cost = receipt_rows[(receipt_rows.date > earlier_cutoff) & receipt_rows.unit_cost_cad.notna()]
        if len(recent_cost):
            older_last = recent_cost[recent_cost.date < (through - timedelta(days=28)).isoformat()] \
                .groupby('sku').unit_cost_cad.last().to_dict()
            latest_last = recent_cost[recent_cost.date >= (through - timedelta(days=14)).isoformat()] \
                .groupby('sku').unit_cost_cad.last().to_dict()

    for source in ('unit_price_cad', 'unit_cost_cad'):
        p[source] = pd.to_numeric(p[source], errors='coerce')

    placed = store['orders'][store['orders'].status.isin(['Placed', 'Partially received'])]
    pending = store['order_lines'].merge(placed[['order_id']], on='order_id', how='inner') if len(placed) else pd.DataFrame()
    inbound = (pending.assign(outstanding=lambda d: (d.qty_ordered - d.qty_received).clip(lower=0))
               .groupby('sku').outstanding.sum().to_dict() if len(pending) else {})

    schedule_cache: dict = {}

    def schedule(supply_id, lead):
        key = (supply_id, lead)
        if key not in schedule_cache:
            sd = supplier_info[supply_id]
            order_day, delivery_day = next_delivery(sd, lead, as_of, now_hour, now_minute=now_minute)
            if order_day:
                _, second = next_delivery(sd, lead, as_of, now_hour, after_order=order_day, now_minute=now_minute)
            else:
                second = None
            schedule_cache[key] = (order_day, delivery_day, second)
        return schedule_cache[key]

    rows = []
    for r in p.itertuples(index=False):
        sku = r.sku
        policy = policies[r.category]
        daily7 = float(sales_7.get(sku, 0)) / 7
        daily28 = float(sales_28.get(sku, 0)) / 28
        daily = round(daily7 * 0.4 + daily28 * 0.6, 3)
        current = int(r.current_units)
        cover = (current / daily if daily else math.inf if current else 0)
        low, target, high, lead = (int(policy[x]) for x in ('low_days', 'target_days', 'high_days', 'lead_days'))
        if daily <= 0 and current == 0:
            status = 'Healthy'
        elif cover < low:
            status = 'Understock'
        elif cover > high:
            status = 'Overstock'
        else:
            status = 'Healthy'
        urgent = bool(daily > 0 and cover <= lead)
        cost = float(r.unit_cost_cad) if pd.notna(r.unit_cost_cad) else np.nan
        price = float(r.unit_price_cad)
        supply_id = pref_supplier.get(sku)
        pack = int(pref_pack[sku]) if sku in pref_pack else 1
        incoming = int(inbound.get(sku, 0))
        if supply_id and supply_id in supplier_info:
            order_day, delivery_day, second_delivery = schedule(supply_id, lead)
        else:
            order_day = delivery_day = second_delivery = None
        lag = max(0, (delivery_day - as_of).days) if delivery_day else lead
        reorder_trigger = daily * (low + lag)
        target_units = ceil(daily * (target + lag) - 1e-9) if daily > 0 else 0
        raw = max(0, target_units - current - incoming)
        should_reorder = (daily > 0 and current + incoming < reorder_trigger and status != 'Overstock')
        order_units = int(ceil(raw / pack) * pack) if should_reorder and raw else 0
        ceiling_units = int(floor(daily * high)) if daily > 0 else 0
        excess = max(0, current - ceiling_units) if status == 'Overstock' else 0
        old, new = older_last.get(sku), latest_last.get(sku)
        cost_up_pct = ((new / old - 1) * 100 if old is not None and new is not None and old > 0 else np.nan)
        if daily > 0 and (status == 'Understock' or order_units):
            reason = f'{current} on hand, about {cover:.1f} days at {daily:.1f}/day; minimum {low} days.'
            if delivery_day:
                reason += f' Next supplier delivery: {delivery_day.isoformat()}.'
            if incoming:
                reason += f' {incoming} units already on an approved order.'
        elif status == 'Overstock':
            reason = f'{current} on hand, {cover:.1f} days of cover; category ceiling {high} days.'
        else:
            reason = f'{current} units on hand; coverage is within this category policy.' if daily else 'No recent sales; review stock before ordering.'
        rows.append({
            'sku': sku, 'item_name': r.item_name, 'category': r.category, 'barcode': r.barcode,
            'status': status, 'critical': urgent, 'current_units': current,
            'velocity_7d': round(daily7, 2), 'velocity_28d': round(daily28, 2),
            'daily_units': daily, 'days_cover': round(cover, 2) if isfinite(cover) else math.inf,
            'sold_14d': int(sales_14.get(sku, 0)), 'received_14d': int(receipts_14.get(sku, 0)),
            'low_days': low, 'target_days': target, 'high_days': high, 'lead_days': lead,
            'supplier_id': supply_id, 'case_pack': pack,
            'next_order_day': order_day.isoformat() if order_day else '',
            'next_delivery_day': delivery_day.isoformat() if delivery_day else '',
            'following_delivery_day': second_delivery.isoformat() if second_delivery else '',
            'pending_units': incoming, 'suggested_order_units': order_units,
            'suggested_order_cost_cad': round(order_units * cost, 2) if isfinite(cost) else np.nan,
            'inventory_value_cad': round(current * cost, 2) if isfinite(cost) else np.nan,
            'excess_units': excess, 'excess_value_cad': round(excess * cost, 2) if isfinite(cost) else np.nan,
            'unit_cost_cad': cost, 'unit_price_cad': price, 'target_margin': float(policy['target_margin']),
            'price_sensitive': int(r.price_sensitive), 'track_dates': int(policy['track_dates']),
            'cost_increase_pct': round(cost_up_pct, 1) if isfinite(cost_up_pct) else np.nan,
            'diagnostic': reason,
        })
    skus = pd.DataFrame(rows)

    category = []
    for cat, grp in skus.groupby('category', sort=False):
        under = int((grp.status == 'Understock').sum())
        over = int((grp.status == 'Overstock').sum())
        health = 'Mixed' if under and over else 'Understock' if under else 'Overstock' if over else 'Healthy'
        category.append({'category': cat, 'health': health, 'understock': under, 'overstock': over,
                         'urgent': int(grp.critical.sum()), 'items': len(grp),
                         'purchase_cad': round(grp.suggested_order_cost_cad.sum(), 2),
                         'excess_cad': round(grp.excess_value_cad.sum(), 2),
                         'attention_score': int(grp.critical.sum()) * 100 + under * 18 + over * 10})
    categories = pd.DataFrame(category).sort_values(['attention_score', 'category'], ascending=[False, True])

    # A silent stockout is a *check shelf* suspicion, not a confirmed lost sale.
    silent_totals: dict = {}
    silent = []
    for s in skus.itertuples(index=False):
        zero_for = int(policies[s.category]['silent_zero_days'])
        if s.current_units <= 0 or s.velocity_28d < 1.1:
            continue
        if zero_for not in silent_totals:
            silent_totals[zero_for] = _totals(sales_rows, through, zero_for)
        if int(silent_totals[zero_for].get(s.sku, 0)) == 0:
            silent.append({'sku': s.sku, 'item_name': s.item_name, 'category': s.category,
                           'days_without_sales': zero_for, 'normally_per_day': s.velocity_28d,
                           'recorded_units': s.current_units,
                           'reason': f'Normally sells {s.velocity_28d:.1f}/day; no recorded sales for {zero_for} complete days, despite {s.current_units} units recorded in stock.'})
    silent = pd.DataFrame(silent, columns=SKU_COLUMNS_SILENT)

    orders = build_order_lines(skus, store, as_of)
    lots = remaining_lots(windowed, as_of, skus)
    markdowns = markdown_plan(lots, skus, store, as_of)
    margins = margin_plan(skus)
    counts = count_list(skus, silent, store, as_of)
    issues, quality = data_quality(windowed, skus, as_of)
    return {
        'skus': skus, 'categories': categories, 'silent': silent, 'order_lines': orders,
        'lots': lots, 'markdowns': markdowns, 'margins': margins,
        'counts': counts, 'issues': issues, 'quality': quality,
        'summary': {
            'categories_attention': int((categories.health != 'Healthy').sum()),
            'understock': int((skus.status == 'Understock').sum()),
            'overstock': int((skus.status == 'Overstock').sum()),
            'purchase_budget_cad': round(orders.order_cost_cad.sum(), 2) if len(orders) else 0,
            'excess_value_cad': round(skus.excess_value_cad.sum(), 2),
            'expiring_cost_cad': round(markdowns.estimated_at_risk_cost.sum(), 2) if len(markdowns) else 0,
            'silent_count': len(silent), 'pending_invoices': int((store['invoices'].status == 'Pending').sum()),
            'margin_opportunity_cad': round(margins.monthly_uplift_if_volume_same.sum(), 2) if len(margins) else 0,
            'data_score': quality['score'],
        }
    }


def analyze_now(store: dict, clock) -> dict:
    """Analyse as of this moment in the store's own time zone."""
    moment = clock.moment()
    return analyze(store, moment.day, moment.hour, moment.minute)


def build_order_lines(skus, store, as_of):
    if skus.empty:
        return pd.DataFrame()
    suppliers = store['suppliers'].set_index('supplier_id')
    names = suppliers['supplier_name'].to_dict()
    types = suppliers['supplier_type'].to_dict()
    minimums = suppliers['minimum_order_cad'].to_dict()
    rows = []
    for r in skus[skus.suggested_order_units > 0].itertuples(index=False):
        if not r.supplier_id or r.supplier_id not in names:
            continue
        rows.append({'supplier_id': r.supplier_id, 'supplier_name': names[r.supplier_id],
                     'supplier_type': types[r.supplier_id],
                     'sku': r.sku, 'item_name': r.item_name, 'category': r.category,
                     'order_units': r.suggested_order_units, 'case_pack': r.case_pack,
                     'order_cases': r.suggested_order_units // r.case_pack,
                     'unit_cost_cad': r.unit_cost_cad,
                     'order_cost_cad': r.suggested_order_cost_cad,
                     'missing_cost': pd.isna(r.unit_cost_cad),
                     'order_day': r.next_order_day, 'delivery_day': r.next_delivery_day,
                     'minimum_order_cad': float(minimums[r.supplier_id]),
                     'reason': r.diagnostic})
    return pd.DataFrame(rows, columns=ORDER_COLUMNS)


def remaining_lots(store, as_of, skus):
    original = store['lots'].copy()
    if original.empty:
        return pd.DataFrame(columns=['lot_id', 'sku', 'best_before', 'remaining_units', 'days_left'])
    original['remaining_units'] = original.starting_units.astype(int)
    baseline = store['meta']['baseline_date']
    events = store['movements']
    events = events[(events.date > baseline) & (events.date <= as_of.isoformat())].copy()
    events = events[(events.kind.isin(['sale', 'waste', 'donation', 'surplus_sale'])) |
                    ((events.kind == 'adjustment') & (events.units < 0))]
    verified = store.get('movement_lots', pd.DataFrame())
    verified_lookup = ({mid: dict(zip(group.lot_id, group.units)) for mid, group in verified.groupby('movement_id')}
                       if len(verified) else {})
    if not events.empty:
        # Events for SKUs without lots and without an explicit lot link cannot change anything.
        relevant = events.sku.isin(set(original.sku)) | events.movement_id.isin(set(verified_lookup))
        events = events[relevant].sort_values(['date', 'movement_id'])
    if not events.empty:
        remaining = original['remaining_units'].to_numpy().copy()
        first_position = {}
        by_sku: dict = {}
        for pos, (lot_id, sku, received, best_before) in enumerate(
                zip(original.lot_id, original.sku, original.received_date, original.best_before)):
            first_position.setdefault(lot_id, pos)
            by_sku.setdefault(sku, []).append((best_before, received, pos))
        for sku in by_sku:      # first-expiring-first-out; ties keep ledger order (stable sort)
            by_sku[sku].sort(key=lambda t: (t[0], t[1]))
        for event in events.itertuples(index=False):
            consume = abs(int(event.units))
            explicit = verified_lookup.get(event.movement_id, {})
            # Confirmed lot-specific removal takes precedence over assumptions.
            if explicit:
                for lot_id, qty in explicit.items():
                    if lot_id in first_position:
                        remaining[first_position[lot_id]] -= int(qty)
                continue
            # General POS sales are *estimated* FEFO consumption.
            for best_before, received, pos in by_sku.get(event.sku, ()):
                if received > event.date:
                    continue
                take = min(consume, max(0, int(remaining[pos])))
                remaining[pos] -= take
                consume -= take
                if consume <= 0:
                    break
        original['remaining_units'] = remaining
    original = original.merge(skus[['sku', 'item_name', 'category', 'unit_cost_cad', 'daily_units', 'current_units']],
                              on='sku', how='left')
    original['days_left'] = original.best_before.map(lambda v: (date.fromisoformat(v) - as_of).days)
    original['estimated_at_risk_units'] = [
        max(0, int(r.remaining_units) - int(ceil(float(r.daily_units) * max(0, int(r.days_left)))))
        for r in original.itertuples(index=False)]
    original['estimated_at_risk_cost'] = original.estimated_at_risk_units * original.unit_cost_cad
    return original


def markdown_plan(lots, skus, store, as_of):
    if lots.empty:
        return pd.DataFrame(columns=['sku', 'estimated_at_risk_cost'])
    policies = store['policies'].set_index('category').to_dict('index')
    price_of = dict(zip(skus.sku, skus.unit_price_cad))
    rows = []
    for r in lots.itertuples(index=False):
        if r.remaining_units < 1 or r.days_left > 5:
            continue
        if r.days_left < 0:
            continue  # No automatic sale recommendation after best-before.
        policy = policies[r.category]
        if not bool(policy['track_dates']):
            continue
        discount = 0.35 if r.days_left <= 1 else 0.25 if r.days_left <= 3 else 0.10
        discount = min(discount, float(policy['max_markdown_pct']))
        original = float(price_of[r.sku])
        newprice = round(original * (1 - discount), 2)
        rows.append({'lot_id': r.lot_id, 'sku': r.sku, 'item_name': r.item_name, 'category': r.category,
                     'best_before': r.best_before, 'days_left': int(r.days_left),
                     'remaining_units': int(r.remaining_units),
                     'estimated_at_risk_units': int(r.estimated_at_risk_units),
                     'estimated_at_risk_cost': r.estimated_at_risk_cost if pd.notna(r.estimated_at_risk_cost) else 0,
                     'discount_pct': discount, 'old_price_cad': original, 'suggested_price_cad': newprice,
                     'cost_floor_warning': bool(pd.notna(r.unit_cost_cad) and newprice < float(r.unit_cost_cad)),
                     'note': 'Estimates use first-expiring-first-out allocation; verify physical lots and POS price before applying.'})
    if not rows:
        return pd.DataFrame(columns=MARKDOWN_COLUMNS)
    return pd.DataFrame(rows, columns=MARKDOWN_COLUMNS).sort_values(
        ['days_left', 'estimated_at_risk_units'], ascending=[True, False])


def margin_plan(skus):
    rows = []
    for r in skus.itertuples(index=False):
        if not pd.notna(r.unit_cost_cad) or r.unit_cost_cad <= 0:
            continue
        now = (r.unit_price_cad - r.unit_cost_cad) / r.unit_price_cad
        target = float(r.target_margin)
        if now >= target - 0.015:
            continue
        target_price = r.unit_cost_cad / (1 - target)
        max_raise = 0.03 if r.price_sensitive else 0.15
        suggestion = min(target_price, r.unit_price_cad * (1 + max_raise))
        suggestion = ceil(suggestion * 20 - 1e-10) / 20
        if suggestion <= r.unit_price_cad:
            suggestion = round(r.unit_price_cad + 0.05, 2)
        margin_after = (suggestion - r.unit_cost_cad) / suggestion
        monthly_sales = r.velocity_28d * 30
        potential = monthly_sales * (suggestion - r.unit_price_cad)
        rows.append({'sku': r.sku, 'item_name': r.item_name, 'category': r.category,
                     'price_sensitive': bool(r.price_sensitive), 'unit_cost_cad': r.unit_cost_cad,
                     'current_price_cad': r.unit_price_cad, 'margin_now_pct': round(now * 100, 1),
                     'target_margin_pct': round(target * 100, 1),
                     'suggested_price_cad': round(suggestion, 2), 'margin_after_pct': round(margin_after * 100, 1),
                     'monthly_uplift_if_volume_same': round(potential, 2),
                     'cost_increase_pct': r.cost_increase_pct,
                     'note': 'Review competitor prices for staples; forecast assumes unchanged units and excludes tax.'})
    if not rows:
        return pd.DataFrame(columns=MARGIN_COLUMNS)
    return pd.DataFrame(rows, columns=MARGIN_COLUMNS).sort_values('monthly_uplift_if_volume_same', ascending=False)


def count_list(skus, silent, store, as_of):
    if skus.empty:
        return pd.DataFrame()
    recent_counts = store['counts']
    recent_counts = recent_counts[recent_counts.date == as_of.isoformat()] if len(recent_counts) else recent_counts
    done = set(recent_counts.sku)
    s = skus.copy()
    silent_skus = set(silent.sku)
    history = store['counts']
    mismatch = set(history.loc[history.adjustment_units != 0, 'sku']) if len(history) else set()
    in_silent = s.sku.isin(silent_skus)
    in_mismatch = s.sku.isin(mismatch)
    s['count_priority'] = (in_silent.astype(int) * 125 +
                           in_mismatch.astype(int) * 30 +
                           np.log1p(s.inventory_value_cad.fillna(0).clip(lower=0)) * 5 +
                           np.log1p(s.unit_cost_cad.fillna(0).clip(lower=0)) * 4 +
                           s.critical.astype(int) * 10)
    s['count_reason'] = np.where(in_silent, 'No sales despite recorded stock',
                                 np.where(in_mismatch, 'Previous count mismatch',
                                          'High stock value or important item'))
    # Cap the entire day's suggested work at ~10 checks; don't refill with
    # another ten items every time one count is completed.
    remaining_slots = max(0, 10 - len(done))
    chosen = s[~s.sku.isin(done)].sort_values('count_priority', ascending=False).head(remaining_slots)
    return chosen[['sku', 'item_name', 'category', 'current_units',
                   'inventory_value_cad', 'count_reason', 'count_priority']].reset_index(drop=True)


def data_quality(store, skus, as_of):
    problems = []
    flagged = store['staged_issues']
    flagged = flagged[flagged.status == 'open'] if len(flagged) else flagged
    cost_of = skus.set_index('sku').unit_cost_cad
    for row in flagged.itertuples(index=False):
        if row.issue_type == 'unidentified_sale':
            impact = round(float(row.reported_qty) * float(row.unit_price_cad), 2)
            desc = f'Unmatched POS sale: {row.description}'
        else:
            skucost = cost_of.get(row.sku, np.nan)
            # A negative reading has no valid on-hand valuation; this is an
            # indicative exposure, never a claim of verified loss.
            impact = abs(int(row.reported_onhand)) * float(skucost) if pd.notna(skucost) else 0
            desc = f'Impossible stock reading for {row.sku}: {int(row.reported_onhand)} units'
        problems.append({'issue_id': row.issue_id, 'kind': row.issue_type, 'sku': row.sku,
                         'description': desc, 'impact_cad': round(impact, 2),
                         'action': 'Match sale' if row.issue_type == 'unidentified_sale' else 'Verify count'})
    for row in skus[skus.unit_cost_cad.isna()].itertuples(index=False):
        problems.append({'issue_id': f'cost:{row.sku}', 'kind': 'missing_cost', 'sku': row.sku,
                         'description': f'Missing purchase cost for {row.item_name}',
                         'impact_cad': round(row.current_units * row.unit_price_cad * 0.5, 2),
                         'action': 'Enter cost'})
    products = store['products'].copy()
    if len(products):
        valid = products[products.barcode.fillna('').astype(str).str.strip() != '']
        dup = valid[valid.barcode.duplicated(keep=False)]
        position = {sku: i for i, sku in enumerate(skus.sku)}
        for barcode, group in dup.groupby('barcode'):
            impacted = skus.iloc[sorted(position[s] for s in group.sku if s in position)]
            val = round((impacted.velocity_28d * 28 * impacted.unit_price_cad).sum(), 2)
            problems.append({'issue_id': f'barcode:{barcode}', 'kind': 'duplicate_barcode',
                             'sku': ', '.join(group.sku), 'description': f'Duplicate barcode {barcode} on {len(group)} products',
                             'impact_cad': val, 'action': 'Correct barcode'})
    issues = pd.DataFrame(problems, columns=['issue_id', 'kind', 'sku', 'description', 'impact_cad', 'action']).sort_values(
        ['impact_cad', 'issue_id'], ascending=[False, True]).reset_index(drop=True)
    unidentified = flagged[flagged.issue_type == 'unidentified_sale'] if len(flagged) else flagged
    unseen_value = (unidentified.reported_qty * unidentified.unit_price_cad).sum() if len(unidentified) else 0
    moves = store['movements']
    start = (as_of - timedelta(days=28)).isoformat()
    recent = moves[(moves.kind.isin(['sale', 'surplus_sale'])) & (moves.date > start) & (moves.date <= as_of.isoformat())]
    known_value = (recent.units * recent.unit_price_cad).sum() if len(recent) else 0
    share = (float(unseen_value) / (float(unseen_value) + float(known_value))) if unseen_value + known_value else 0.0
    missing = int(skus.unit_cost_cad.isna().sum())
    bad = int((flagged.issue_type == 'impossible_count').sum()) if len(flagged) else 0
    duplicates = int(sum(issues.kind == 'duplicate_barcode'))
    # An intuitive bounded composite; item counts and revenue share are visible.
    penalty = min(20, share * 350) + min(15, missing * 3) + min(15, bad * 2) + min(12, duplicates * 6)
    score = max(0, round(100 - penalty))
    return issues, {'score': score, 'unidentified_sales_share': round(share * 100, 2),
                    'unidentified_sales_cad': round(float(unseen_value), 2),
                    'missing_cost_items': missing, 'impossible_counts': bad,
                    'duplicate_barcodes': duplicates, 'open_issues': len(issues)}
