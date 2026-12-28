"""Reproducible six-month Canadian single-store simulation, including demo problems.

Ported from V2 (`legacy_v2/stockpilot/synthetic.py`) with neutral column names; a test proves the
output equals V2's for the same seed once the names are mapped.

Historical daily stock is generated *from* actual daily receipts and sales.
Every SKU/day obeys opening + receipts - sales == closing and closing >= 0.
Pending invoices and bad source rows are kept outside the accepted stock ledger.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from collections import defaultdict
import math
import numpy as np
import pandas as pd
from .config import (
 CATEGORIES, ITEMS, SUPPLIERS, LOW_STOCK_SKUS, HIGH_STOCK_SKUS,
 SILENT_SKUS, MISSING_COST_SKUS, COST_INCREASE_SKUS, DUPLICATE_BARCODE_SKUS,
)


def dataset(today: date, seed: int = 314159) -> dict[str, pd.DataFrame]:
    """The store's business date is required: the server's date must never decide it (ADR 0004)."""
    rng = np.random.default_rng(seed)
    start = today - timedelta(days=180)
    policies = pd.DataFrame(CATEGORIES, columns=[
        'category','low_days','target_days','high_days','lead_days','target_margin','track_dates'])
    policies['silent_zero_days'] = 3
    policies['max_markdown_pct'] = np.where(policies['track_dates'] == 1, 0.35, 0.20)
    suppliers = pd.DataFrame(SUPPLIERS, columns=[
        'supplier_id','supplier_name','supplier_type','order_weekdays','delivery_weekdays',
        'order_cutoff','minimum_order','lead_days'])
    product_rows, mapping_rows = [], []
    historical_sales, historical_receipts, history_stock = [], [], []
    sample_day_sales, sample_day_receipts = [], []
    ending_stock = {}
    costs_last = {}
    for category_number, (category, entries) in enumerate(ITEMS.items()):
        policy = policies.loc[policies.category == category].iloc[0]
        for index, (sku, name, price, base_cost, rate, supplier_id, pack, staple) in enumerate(entries):
            barcode = f"630000{category_number * 5 + index + 1:07d}"
            if sku in DUPLICATE_BARCODE_SKUS:
                barcode = '630001230012'
            final_cost = None if sku in MISSING_COST_SKUS else round(base_cost * (1.12 if sku in COST_INCREASE_SKUS else 1), 2)
            product_rows.append({
                'sku':sku,'item_name':name,'category':category,'barcode':barcode,
                'unit':'each','unit_price':price,'unit_cost':final_cost,
                'price_sensitive':int(bool(staple)),'tax_class': 'Basic grocery' if category in (
                    'Dairy & Eggs','Bakery & Sandwiches','Rice & Grains','Deli & Chilled') else 'Review GST/HST',
            })
            mapping_rows.append({
                'supplier_id':supplier_id,'supplier_sku':f'{supplier_id.replace("SUP-", "S")}-{sku}',
                'sku':sku,'case_pack':pack,'last_case_cost':round(final_cost*pack,2) if final_cost is not None else None,
                'preferred':1,
            })
            incoming = defaultdict(int)
            onhand = math.ceil(rate * (int(policy.target_days) + 6))
            for offset in range(181):
                day = start + timedelta(days=offset)
                iso = day.isoformat()
                opening = int(onhand)
                received = int(incoming[offset])
                # Create reproducible end-of-period exceptions deliberately.
                if sku in HIGH_STOCK_SKUS and offset == 173:
                    received += math.ceil(rate * 48)
                if sku in SILENT_SKUS and offset == 173:
                    received += math.ceil(rate * 18)
                if sku in LOW_STOCK_SKUS and offset == 166:
                    received += max(0, math.ceil(rate * 18) - opening - received)
                weekday_factor = 1.15 if day.weekday() in (5, 6) else 1.0
                seasonality = 1 + 0.075 * math.sin((offset + index * 3) / 14)
                recent = 1.32 if sku in LOW_STOCK_SKUS and offset >= 166 else 1
                slow = 0.65 if sku in HIGH_STOCK_SKUS and offset >= 160 else 1
                requested = int(rng.poisson(max(0.05,rate * weekday_factor * seasonality * recent * slow)))
                if sku in SILENT_SKUS and offset >= 176:
                    requested = 0
                sold = min(opening + received, requested)
                onhand = opening + received - sold
                if offset < 180:
                    # Multiple true transaction lines on busier days, not artificial SKU-day aggregation.
                    if sold:
                        splits = min(sold, int(rng.integers(1,4)))
                        batch = rng.multinomial(sold, [1/splits]*splits)
                        for ticket, units in enumerate(batch):
                            if units > 0:
                                historical_sales.append({
                                    'date':iso,'transaction_id':f'POS-{offset:03d}-{sku}-{ticket}',
                                    'sku':sku,'category':category,'item_name':name,
                                    'barcode':barcode,'units_sold':int(units),'unit_price':price,
                                })
                    history_stock.append({'date':iso,'sku':sku,'opening_stock_units':opening,
                                          'closing_stock_units':onhand})
                else:
                    sample_day_sales.append({'date':iso,'sku':sku,'units_sold':sold,'unit_price':price})
                if received:
                    day_cost = round(base_cost * (1.12 if sku in COST_INCREASE_SKUS and offset >= 168 else 1), 2)
                    costs_last[sku] = day_cost
                    rec_row = {
                        'date':iso,'receipt_id':f'GRN-{offset:03d}-{sku}',
                        'sku':sku,'supplier_id':supplier_id,'units_received':received,
                        'unit_cost':None if sku in MISSING_COST_SKUS else day_cost,
                    }
                    if offset < 180:
                        historical_receipts.append(rec_row)
                    else:
                        sample_day_receipts.append(rec_row)
                # Orders are placed early enough to maintain cover normally.
                projected = onhand + incoming[offset+1] + incoming[offset+2]
                suspend = (sku in LOW_STOCK_SKUS and offset >= 166) or (sku in HIGH_STOCK_SKUS and offset >= 170)
                if offset+2 <=180 and not suspend and projected < rate*(int(policy.low_days)+4):
                    required = max(0,math.ceil(rate*(int(policy.target_days)+7)-projected))
                    packs = math.ceil(required/pack)
                    incoming[offset+2] += packs*pack
            ending_stock[sku] = int(history_stock[-1]['closing_stock_units'])

    products = pd.DataFrame(product_rows)
    mapping = pd.DataFrame(mapping_rows)
    history_sales = pd.DataFrame(historical_sales).sort_values(['date','sku','transaction_id']).reset_index(drop=True)
    history_receipts = pd.DataFrame(historical_receipts,columns=['date','receipt_id','sku','supplier_id','units_received','unit_cost']).sort_values(['date','sku']).reset_index(drop=True)
    history_inventory = pd.DataFrame(history_stock).sort_values(['date','sku']).reset_index(drop=True)
    # Short-life stock is lot-tracked for the demonstration.  Some initial units
    # remain untracked so expiry recommendations are always clearly estimates.
    lots=[]
    for product in product_rows:
        sku, category = product['sku'], product['category']
        if int(policies.loc[policies.category==category,'track_dates'].iloc[0]) == 0:
            continue
        available = int(history_inventory.loc[(history_inventory.sku==sku)&(history_inventory.date==(today-timedelta(days=1)).isoformat()),'closing_stock_units'].iloc[0])
        if not available:
            continue
        tracked = max(0,int(available*0.85))
        proportions = [0.36,0.31,0.33]
        splits=[int(tracked*proportions[0]),int(tracked*proportions[1])]
        splits.append(tracked-sum(splits))
        for ix, (qty,offset) in enumerate(zip(splits,[2,5,10])):
            if not qty: continue
            lots.append({'lot_id':f'LOT-{sku}-{ix+1}', 'sku':sku,
                         'received_date':(today-timedelta(days=4)).isoformat(),
                         'best_before':(today+timedelta(days=offset)).isoformat(),
                         'starting_units':qty,'source_ref':'Demo opening lot'})
    # Demonstration invoice: billed vs actually received; no stock changes until approval.
    sample_invoice_lines=[]
    for invoice_no, supplier_id, choices in [
        ('INV-FRESH-1042','SUP-02',[('DAI-001',24,20),('DAI-003',18,18),('DAI-002',12,12)]),
        ('INV-HOUSE-2250','SUP-05',[('CLN-002',24,24),('CLN-004',12,12)]),
        ('INV-BAKE-0911','SUP-03',[('BAK-001',20,20),('BAK-004',12,11)]),
        ('INV-CASH-8820','SUP-09',[('SNK-005',6,6),('CAN-004',12,12)]),
    ]:
        for line_no,(sku,billed,received) in enumerate(choices,1):
            item=next(x for x in product_rows if x['sku']==sku)
            supplier_sku=next(x['supplier_sku'] for x in mapping_rows if x['sku']==sku)
            newcost=round(float(item['unit_cost'] or 2.0)*(1.06 if line_no==1 else 1),2)
            sample_invoice_lines.append({'invoice_no':invoice_no,'invoice_date':today.isoformat(),
              'supplier_id':supplier_id,'line_no':line_no,'supplier_sku':supplier_sku,
              'description':item['item_name'],'qty_billed':billed,'qty_received':received,
              'unit_cost':newcost,
              'best_before':(today+timedelta(days=7)).isoformat() if category_of(sku)== 'Dairy & Eggs' else (
                    (today+timedelta(days=4)).isoformat() if category_of(sku)== 'Bakery & Sandwiches' else ''),
              'sku':sku})
    # Deliberate invalid records live only in the cleanup staging area, not in inventory.
    staged=[]
    unknown_examples=['Almond pack no POS SKU','Cleaning refill unknown','Unknown canned product',
                      'Unknown bakery barcode','Missing POS lookup for snack','Unmatched milk item']
    for n in range(16):
        staged.append({'issue_id':f'DQ-SALE-{n+1:03d}','issue_type':'unidentified_sale',
                       'source_ref':f'UNMAPPED-{n+1:03d}', 'sku':'', 'date':today.isoformat(),
                       'description':unknown_examples[n%len(unknown_examples)],
                       'reported_qty':1+(n%3),'unit_price':round(3.49+(n%6)*1.5,2),
                       'reported_onhand':'', 'status':'open'})
    for n,sku in enumerate(['SNK-004','DAI-003','HOM-002','BAK-004','KIT-003'],1):
        staged.append({'issue_id':f'DQ-COUNT-{n:03d}','issue_type':'impossible_count',
                       'source_ref':f'COUNT-RAW-{n}', 'sku':sku,'date':today.isoformat(),
                       'description':'Unusable negative on-hand count in an external file',
                       'reported_qty':'','unit_price':'','reported_onhand':-1-n,'status':'open'})
    return {
        'products':products,'suppliers':suppliers,'supplier_items':mapping,'category_policies':policies,
        'sales_history':history_sales,'purchases_history':history_receipts,
        'inventory_history':history_inventory,'opening_lots':pd.DataFrame(lots),
        'invoice_lines_example':pd.DataFrame(sample_invoice_lines),
        'data_quality_examples':pd.DataFrame(staged),
        'daily_sales_example':pd.DataFrame(sample_day_sales),
        'daily_purchases_example':pd.DataFrame(sample_day_receipts),
    }


def category_of(sku: str) -> str:
    return next(category for category,items in ITEMS.items() for x in items if x[0]==sku)


def export_demo(folder: Path, today: date) -> dict[str, Path]:
    folder.mkdir(parents=True,exist_ok=True)
    data = dataset(today)
    created={}
    for key, frame in data.items():
        p=folder/f'{key}.csv'
        frame.to_csv(p,index=False)
        created[key]=p
    return created
