"""Golden behavior tests: all affected inventory actions reconcile and remain reviewable."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import io

import pandas as pd
import pytest

from stockpilot.synthetic import dataset
from stockpilot.store import (
    StoreError, seed_demo, load, balances, import_daily, import_invoice,
    post_invoice, record_count, update_cost, update_barcode, resolve_staged,
    create_order, change_order_status, set_policy, set_supplier_item,
    set_price, prepare_markdown, dispose_stock, import_store, connect,
)
from stockpilot.logic import analyze, next_delivery
from stockpilot.documents import invoice_demo_pdf, pdf_text, parse_template_text, make_label_pdf, purchase_order_pdf

TODAY=date(2026,10,23)


@pytest.fixture
def db(tmp_path):
    path=tmp_path/'single_store.sqlite3'
    seed_demo(path,today=TODAY)
    return path


def evaluate(db):return analyze(load(db),TODAY,now_hour=9)


def test_synthetic_data_is_consistent_and_has_50_skus():
    d=dataset(TODAY)
    assert len(d['products'])==50
    assert d['products'].category.nunique()==10
    assert len(d['inventory_history'])==50*180
    assert len(d['sales_history'])>9000
    assert len(d['purchases_history'])<9000
    inv=d['inventory_history'].set_index(['date','sku'])
    sales=d['sales_history'].groupby(['date','sku']).units_sold.sum().reindex(inv.index,fill_value=0)
    receipt=d['purchases_history'].groupby(['date','sku']).units_received.sum().reindex(inv.index,fill_value=0)
    assert ((inv.opening_stock_units+receipt-sales)==inv.closing_stock_units).all()
    assert (inv.closing_stock_units>=0).all()
    assert d['data_quality_examples'].issue_id.nunique()>=20


def test_demo_retains_mixed_healthy_and_unhealthy_categories(db):
    r=evaluate(db)
    assert {'Mixed','Healthy','Overstock','Understock'}.issubset(set(r['categories'].health))
    assert (r['categories'].health=='Healthy').sum()>=2
    assert (r['categories'].health=='Mixed').sum()>=1
    assert r['summary']['categories_attention']>=4
    assert len(r['skus'])==50


def test_silent_items_and_short_count_list_are_actionable(db):
    r=evaluate(db)
    assert set(['SNK-004','DAI-004','CLN-002']).issubset(set(r['silent'].sku))
    assert len(r['counts'])==10
    assert len(set(r['counts'].sku))==10


def test_quality_ranks_top_20_with_real_sources(db):
    r=evaluate(db)
    assert r['quality']['missing_cost_items']==2
    assert r['quality']['duplicate_barcodes']==1
    assert r['quality']['impossible_counts']==5
    assert len(r['issues'])>=20
    assert r['issues'].impact_cad.is_monotonic_decreasing


def test_order_rounding_and_suppliers(db):
    r=evaluate(db)
    orders=r['order_lines']
    assert len(orders)>2
    assert (orders.order_units%orders.case_pack==0).all()
    assert (orders.order_units>0).all()
    assert orders.order_day.str.len().gt(0).all()
    assert orders.delivery_day.str.len().gt(0).all()


def test_adjusting_category_lead_changes_purchase_decisions(db):
    before=evaluate(db)['skus'].set_index('sku').loc['NUT-001','suggested_order_units']
    policies=load(db)['policies'].set_index('category').loc['Dry Fruits & Nuts'].to_dict()
    policies['lead_days']=10
    set_policy('Dry Fruits & Nuts',policies,path=db)
    after=evaluate(db)['skus'].set_index('sku').loc['NUT-001','suggested_order_units']
    assert after>=before


def test_daily_import_is_idempotent_and_replaces_values(db):
    sku='KIT-001'
    initial=balances(db)[sku]
    record={'date':TODAY.isoformat(),'sku':sku,'units_sold':2,'unit_price_cad':12.99}
    daily=pd.DataFrame([record])
    import_daily(sales=daily,path=db)
    assert balances(db)[sku]==initial-2
    import_daily(sales=daily,path=db)
    assert balances(db)[sku]==initial-2
    record['units_sold']=3
    import_daily(sales=pd.DataFrame([record]),path=db)
    assert balances(db)[sku]==initial-3
    assert load(db)['meta']['last_completed_sales_day']==(TODAY-timedelta(days=1)).isoformat()


def test_import_with_negative_stock_rolls_back(db):
    sku='KIT-001'
    before=balances(db)[sku]
    huge=pd.DataFrame([{'date':TODAY.isoformat(),'sku':sku,'units_sold':before+999,'unit_price_cad':13.99}])
    with pytest.raises(StoreError,match='negative stock'):
        import_daily(sales=huge,path=db)
    assert balances(db)[sku]==before
    assert not ((load(db)['movements'].source=='daily-csv') & (load(db)['movements'].sku==sku)).any()


def test_unknown_sales_quarantined_not_posted_and_no_duplicate(db):
    raw=pd.DataFrame([{'date':TODAY.isoformat(),'sku':'UNKNOWN-077','units_sold':2,'unit_price_cad':5.49}])
    old=balances(db)
    r=import_daily(sales=raw,path=db)
    assert r['quarantined_sales']==1
    assert old==balances(db)
    import_daily(sales=raw,path=db)
    q=load(db)['staged_issues']
    issue=q[q.source_ref=='UNKNOWN-077']
    assert len(issue)==1
    assert issue.iloc[0].reported_qty==2
    resolve_staged(issue.iloc[0].issue_id,sku='KIT-001',path=db)
    assert balances(db)['KIT-001']==old['KIT-001']-2


def test_invoice_pending_does_not_automatically_receive_stock(db):
    before=balances(db)
    assert len(load(db)['invoices'][load(db)['invoices'].status=='Pending'])>=3
    assert balances(db)==before


def _select_invoice(db,supplier='SUP-02'):
    s=load(db)
    inv=s['invoices'][(s['invoices'].supplier_id==supplier)&(s['invoices'].status=='Pending')].iloc[0]
    l=s['invoice_lines'][s['invoice_lines'].invoice_id==inv.invoice_id].copy()
    return inv,l


def test_invoice_posting_received_not_billed_and_idempotent(db):
    invoice,lines=_select_invoice(db)
    before=balances(db)
    post_invoice(invoice.invoice_id,lines[['line_id','sku','qty_received','unit_cost_cad','best_before']],path=db)
    assert balances(db)['DAI-001']==before['DAI-001']+20
    assert balances(db)['DAI-003']==before['DAI-003']+18
    assert load(db)['invoices'].set_index('invoice_id').loc[invoice.invoice_id,'status']=='Posted'
    with pytest.raises(StoreError,match='already posted'):
        post_invoice(invoice.invoice_id,lines[['line_id','sku','qty_received','unit_cost_cad','best_before']],path=db)
    assert balances(db)['DAI-001']==before['DAI-001']+20


def test_invoice_requires_best_before_for_short_life(db):
    invoice,lines=_select_invoice(db)
    lines['best_before']=''
    before=balances(db)
    with pytest.raises(StoreError,match='best-before'):
        post_invoice(invoice.invoice_id,lines[['line_id','sku','qty_received','unit_cost_cad','best_before']],path=db)
    assert before==balances(db)


def test_invoice_daily_purchase_duplicate_guard(db):
    inv,lines=_select_invoice(db)
    sku='DAI-001'
    raw=pd.DataFrame([{'date':TODAY.isoformat(),'sku':sku,'units_received':20,'unit_cost_cad':4.4}])
    import_daily(receipts=raw,path=db)
    before=balances(db)
    with pytest.raises(StoreError,match='daily receipt CSV already'):
        post_invoice(inv.invoice_id,lines[['line_id','sku','qty_received','unit_cost_cad','best_before']],path=db)
    assert before==balances(db)


def test_physical_count_changes_ledger_and_resolves_bad_count(db):
    s=load(db)
    issue=s['staged_issues'][(s['staged_issues'].issue_type=='impossible_count')].iloc[0]
    expected=balances(db)[issue.sku]
    outcome=resolve_staged(issue.issue_id,action='count',verified_count=expected+3,path=db)
    assert outcome['adjustment']==3
    assert balances(db)[issue.sku]==expected+3
    assert load(db)['staged_issues'].set_index('issue_id').loc[issue.issue_id,'status']=='resolved'
    assert len(load(db)['counts'])==1


def test_quality_score_improves_after_correcting_cost_and_duplicate(db):
    initial=evaluate(db)['quality']['score']
    update_cost('KIT-005',4.25,path=db)
    update_cost('CAN-005',1.3,path=db)
    update_barcode('KIT-003','6300009999999',path=db)
    better=evaluate(db)['quality']
    assert better['score']>initial
    assert better['missing_cost_items']==0
    assert better['duplicate_barcodes']==0


def test_draft_order_has_no_stock_and_supplier_minimum_protected(db):
    lines=evaluate(db)['order_lines']
    sid='SUP-01'
    own=lines[lines.supplier_id==sid]
    assert len(own)>0
    before=balances(db)
    oid=create_order(sid,own.to_dict('records'),own.iloc[0].delivery_day,TODAY.isoformat(),path=db)
    assert before==balances(db)
    assert load(db)['orders'].set_index('order_id').loc[oid,'status']=='Draft'
    with pytest.raises(StoreError,match='draft already exists'):
        create_order(sid,own.to_dict('records'),own.iloc[0].delivery_day,TODAY.isoformat(),path=db)
    subtotal=float((own.order_units*own.unit_cost_cad).sum())
    minimum=float(load(db)['suppliers'].set_index('supplier_id').loc[sid,'minimum_order_cad'])
    if subtotal>=minimum:
        change_order_status(oid,'Placed',path=db)
        assert load(db)['orders'].set_index('order_id').loc[oid,'status']=='Placed'
    assert before==balances(db)


def test_manual_supplier_can_be_assigned_to_existing_sku(db):
    set_supplier_item('RIC-001','SUP-09','CASH-RIC-001',12,path=db)
    m=load(db)['supplier_items']
    active=m[(m.sku=='RIC-001')&(m.preferred==1)]
    assert len(active)==1
    assert active.iloc[0].supplier_id=='SUP-09'
    assert active.iloc[0].case_pack==12


def test_markdown_label_does_not_change_inventory_or_regular_price(db):
    r=evaluate(db)
    row=r['markdowns'].iloc[0]
    before=balances(db)
    s=load(db)
    price=s['products'].set_index('sku').loc[row.sku,'unit_price_cad']
    markid=prepare_markdown(row.sku,row.lot_id,0.15,1,TODAY.isoformat(),path=db)
    assert before==balances(db)
    assert load(db)['products'].set_index('sku').loc[row.sku,'unit_price_cad']==price
    assert markid in set(load(db)['markdowns'].markdown_id)


def test_waste_and_surplus_reduce_stock_only_on_confirmation(db):
    sku='KIT-001';before=balances(db)[sku]
    dispose_stock(sku,2,'waste',TODAY.isoformat(),path=db)
    assert balances(db)[sku]==before-2
    dispose_stock(sku,1,'surplus_sale',TODAY.isoformat(),recovered_price=3,path=db)
    assert balances(db)[sku]==before-3
    with pytest.raises(StoreError,match='negative stock'):
        dispose_stock(sku,before+30,'donation',TODAY.isoformat(),path=db)
    assert balances(db)[sku]==before-3


def test_owner_price_change_is_not_a_stock_movement(db):
    sku='NUT-003';before=balances(db)
    set_price(sku,11.49,TODAY.isoformat(),path=db)
    assert balances(db)==before
    assert load(db)['products'].set_index('sku').loc[sku,'unit_price_cad']==11.49
    assert len(load(db)['price_changes'])==1


def test_calendar_respects_order_cutoffs_and_delivery_weekdays():
    s={'order_weekdays':'0,3','delivery_weekdays':'1,4','order_cutoff':'15:30','lead_days':2}
    thursday=date(2026,10,22)
    today_order,deliver=next_delivery(s,2,thursday,now_hour=15,now_minute=15)
    assert today_order==thursday
    assert deliver.weekday() in (1,4)
    next_order,_=next_delivery(s,2,thursday,now_hour=15,now_minute=45)
    assert next_order>thursday


def test_pdf_invoice_and_printable_label_exports():
    examples=dataset(TODAY)
    lines=examples['invoice_lines_example']; part=lines[lines.invoice_no=='INV-FRESH-1042']
    pdf=invoice_demo_pdf(part)
    assert pdf[:4]==b'%PDF'
    detected=parse_template_text(pdf_text(pdf),'SUP-02','FRESH-1042',TODAY.isoformat())
    assert len(detected)==len(part)
    assert detected.qty_billed.tolist()==part.qty_billed.tolist()
    label=make_label_pdf([{'sku':'BAK-001','item_name':'Bread','new_price_cad':2.99,
        'old_price_cad':3.99,'lot_id':'LOT-A'}])
    assert label[:4]==b'%PDF'


def test_v1_three_file_history_can_be_onboarded(tmp_path):
    # V1's original three CSV schemas are also included in our V2 demo,
    # allowing this regression test to run without any external files.
    prepared=dataset(TODAY)
    cols={
        'sales_history':['date','sku','category','item_name','units_sold','unit_price_cad'],
        'purchases_history':['date','sku','units_received','unit_cost_cad'],
        'inventory_history':['date','sku','opening_stock_units','closing_stock_units'],
    }
    history={name:prepared[name][fields].copy() for name,fields in cols.items()}
    p=tmp_path/'legacy.sqlite'
    result=import_store(history,path=p,name='Legacy V1 Store')
    assert result['skus']==50
    assert len(balances(p))==50
    assert len(load(p)['products'])==50
    assert len(load(p)['supplier_items'])==0
