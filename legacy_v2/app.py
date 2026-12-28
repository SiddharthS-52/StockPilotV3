"""StockPilot V2 - one screen, clear owner-approved actions, one store."""
from __future__ import annotations

import hmac
import math
import os
from datetime import date, datetime, timedelta
from html import escape
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from stockpilot import __version__
from stockpilot.documents import (
    read_invoice_attachment, invoice_demo_pdf, make_label_pdf, purchase_order_pdf,
)
from stockpilot.logic import analyze, money
from stockpilot.store import (
    StoreError, installed, seed_demo, import_store, load, import_daily, import_invoice,
    post_invoice, record_count, update_barcode, update_cost, resolve_staged,
    create_order, change_order_status, set_policy, set_supplier, set_price,
    prepare_markdown, dispose_stock, set_supplier_item, add_supplier,
)
from stockpilot.synthetic import dataset

ROOT=Path(__file__).resolve().parent
st.set_page_config(page_title='StockPilot | Your Store, Under Control',page_icon='📦',layout='wide',initial_sidebar_state='expanded')

STYLE="""
<style>
:root{--ink:#133a34;--muted:#637b75;--bg:#f5f8f6;--border:#dfebe5;}
[data-testid="stAppViewContainer"]{background:#f7f9f8;}
[data-testid="stHeader"]{background:#f7f9f8;}
.block-container{padding-top:1.5rem;padding-bottom:4rem;max-width:1510px;}
h1,h2,h3{letter-spacing:-.04em;color:#183d36;}
[data-testid="stMetric"]{border:1px solid #deebe5;background:white;border-radius:16px;padding:15px 16px;min-height:118px;box-shadow:0 3px 10px rgba(10,45,34,.025);}
[data-testid="stMetricLabel"]{font-size:13px;font-weight:700;color:#628078;}
[data-testid="stMetricValue"]{font-size:25px;letter-spacing:-.03em;color:#113a30;}
[data-testid="stMetricDelta"]{font-size:12px;}
[data-testid="stSidebar"]{background:#eef5f1;border-right:1px solid #dce7df;}
[data-testid="stForm"]{background:#ffffff;border:1px solid #e0ece5;border-radius:16px;padding:16px;}
[data-testid="stExpander"]{background:white;border-radius:12px;}
.stButton>button[kind="primary"],.stFormSubmitButton>button[kind="primary"]{background:#176a54;color:white;border-radius:11px;border:none;}
.stButton>button:not([kind="primary"]),.stDownloadButton>button{border-radius:11px;}
div[data-testid="stDataFrame"]{border:1px solid #dfebe5;border-radius:12px;overflow:hidden;}
.headline{font-size:32px;font-weight:850;line-height:1.15;color:#16473b;letter-spacing:-.05em;}
.eyebrow{font-size:11px;letter-spacing:.14em;font-weight:800;color:#68857c;margin-bottom:8px;}
.subtitle{font-size:14px;color:#6c8178;margin:6px 0 8px;}
.action-card{border:1px solid #e0ebe5;border-radius:14px;padding:14px 16px;background:white;min-height:107px;}
.action-title{font-weight:800;color:#183d35;font-size:15px;margin-bottom:5px;}
.action-meta{color:#70827b;font-size:12px;line-height:1.5;}
.card-label{font-size:11px;letter-spacing:.08em;font-weight:750;color:#68837b;}
.helper{font-size:12px;color:#688078;line-height:1.6;}
.notice{padding:13px 15px;border-radius:12px;background:#edf7f3;border:1px solid #cce7da;color:#296250;font-size:13px;}
.section-kicker{font-size:12px;letter-spacing:.09em;text-transform:uppercase;color:#789087;font-weight:800;margin-top:9px;}
.section-bar{border-top:1px solid #dce9e1;padding-top:18px;margin-top:12px;}
.pill{border-radius:99px;padding:3px 10px;font-size:11px;font-weight:700;background:#dcefe6;color:#21735b;}
.status-warn{background:#fff0d9;color:#89560c;}.status-bad{background:#ffe4df;color:#973b2f;}
[data-testid="stVerticalBlockBorderWrapper"]{border-radius:15px;}
</style>
"""
st.markdown(STYLE,unsafe_allow_html=True)


def local_now():
    try:return datetime.now(ZoneInfo(os.getenv('STOCKPILOT_TIMEZONE','America/Toronto')))
    except Exception:return datetime.now()


def notify(text:str,kind='success'):
    st.session_state['flash']=(kind,text)
    st.rerun()


def render_flash():
    flash=st.session_state.pop('flash',None)
    if flash:
        func=st.success if flash[0]=='success' else st.warning
        func(flash[1])


def login():
    if st.session_state.get('authenticated'):return
    st.write('')
    a,b,c=st.columns([1,1.2,1])
    with b:
        st.markdown('<p style="font-size:38px;font-weight:850;text-align:center;color:#176a54;margin:25px 0 1px">▣ StockPilot</p>',unsafe_allow_html=True)
        st.markdown('<p style="text-align:center;color:#6d837a">Simple daily decisions for your grocery store</p>',unsafe_allow_html=True)
        with st.form('sign-in'):
            st.subheader('Welcome back')
            username=st.text_input('Username',placeholder='owner')
            password=st.text_input('Password',type='password')
            if st.form_submit_button('Open my store',type='primary',use_container_width=True):
                user=os.getenv('STOCKPILOT_USERNAME','owner')
                pwd=os.getenv('STOCKPILOT_PASSWORD','demo123')
                if hmac.compare_digest(username,user) and hmac.compare_digest(password,pwd):
                    st.session_state.authenticated=True;st.rerun()
                else:st.error('That username or password does not match.')
        if 'STOCKPILOT_PASSWORD' not in os.environ:
            st.caption('Local demo login: **owner** / **demo123**. Not intended for public deployment.')
    st.stop()


def csvbytes(df):return df.to_csv(index=False).encode('utf-8-sig')


def csvupload(file):
    try:
        if file is None:return None
        return pd.read_csv(BytesIO(file.getvalue()),dtype={'sku':str,'barcode':str,'supplier_sku':str,'transaction_id':str})
    except Exception as exc:raise StoreError(f'Could not read {file.name} as a CSV: {exc}') from exc


def sidebar(store,report,today):
    with st.sidebar:
        st.markdown('<p style="font-size:27px;font-weight:900;color:#155a48;margin:4px 0 0;letter-spacing:-1px">▣ StockPilot</p>',unsafe_allow_html=True)
        st.caption('ONE STORE  ·  CANADIAN DOLLARS  ·  V2')
        st.write(f"**{store['meta'].get('store_name','My store')}**")
        st.caption(f"{len(store['products'])} products  ·  {len(store['policies'])} categories")
        st.divider()
        with st.expander('Update daily sales & purchases',expanded=True):
            st.caption('One-time history was loaded already. Every new day, upload only POS sales and/or goods you actually received.')
            sales=st.file_uploader('Today / latest sales CSV',type='csv',key='file_daily_sales')
            rec=st.file_uploader('Received purchases CSV',type='csv',key='file_daily_rec')
            if st.button('Save daily updates',type='primary',use_container_width=True,key='import_daily'):
                try:
                    imported=import_daily(csvupload(sales),csvupload(rec))
                    notify(f"Daily records saved: {imported['rows_imported']} SKU/day updates; {imported['quarantined_sales']} unknown sales sent to Data Health. Stock recalculated.")
                except (StoreError,ValueError) as e:st.error(str(e))
        with st.expander('Download example files'):
            # Refresh sample dates to the computer's current Canadian store day.
            live_demo=dataset(today)
            for filename,desc in [
                ('daily_sales_example.csv','Example: daily sales'),
                ('daily_purchases_example.csv','Example: goods received'),
                ('invoice_lines_example.csv','Invoice-line template'),
                ('sample_wholesaler_invoice.pdf','Sample supplier PDF')]:
                if filename.endswith('.pdf'):
                    available=live_demo['invoice_lines_example']
                    sampled=available[available.invoice_no=='INV-FRESH-1042']
                    body=invoice_demo_pdf(sampled)
                else:body=csvbytes(live_demo[filename.removesuffix('.csv')])
                st.download_button('↓ '+desc,body,file_name=filename,
                    mime='application/pdf' if filename.endswith('.pdf') else 'text/csv',
                    use_container_width=True,key='file-'+filename)
            if st.button('Download full synthetic data list',use_container_width=True,key='focus_setup'):
                st.session_state.focus='Settings & data';st.rerun()
        with st.expander('Onboard a different store'):
            st.caption('Upload the three original V1-compatible history files. You can also add an enriched product and supplier catalog for V2 capabilities.')
            files={}
            for key,label in [('sales_history','6-month sales'),('purchases_history','6-month received purchases'),('inventory_history','Historical stock')]:
                files[key]=st.file_uploader(label+' CSV',type='csv',key='onboard-'+key)
            for key,label in [('products','Product list (optional)'),('suppliers','Suppliers (optional)'),
                              ('supplier_items','Supplier item codes (optional)'),('category_policies','Category policies (optional)'),
                              ('opening_lots','Existing dated batches (optional)')]:
                files[key]=st.file_uploader(label,type='csv',key='onboard-'+key)
            new_name=st.text_input('Store name',value='My Neighbourhood Store')
            agree=st.checkbox('Replace current store data permanently',key='agree_onboard')
            if st.button('Check and import history',disabled=not agree,use_container_width=True):
                try:
                    for field in ('sales_history','purchases_history','inventory_history'):
                        if files[field] is None:raise StoreError(f'Upload {field}.')
                    bundle={k:csvupload(v) for k,v in files.items() if v is not None}
                    result=import_store(bundle,name=new_name)
                    st.session_state.focus='Data fixes'
                    notify(f"Store onboarded: {result['skus']} products, {result['categories']} categories. Import the optional supplier catalog for purchase orders.")
                except (StoreError,ValueError) as exc:st.error(str(exc))
        with st.expander('Reset demonstration data'):
            st.caption('Restores the clean synthetic transaction history, pending supplier invoices and deliberate data-quality examples.')
            agree=st.checkbox('I understand all local changes will be lost',key='agree_reset')
            if st.button('Reset demo store',disabled=not agree,use_container_width=True):
                try:
                    seed_demo(today=today)
                    st.session_state.focus='Data fixes'
                    notify('Demonstration store reset and ready to explore.')
                except Exception as exc:st.error(str(exc))
        st.divider()
        if st.button('Sign out',use_container_width=True):
            st.session_state.authenticated=False;st.rerun()
        st.caption('Local demonstration. Owner approvals required. No AI assistant or cloud connection.')


def panel_heading(title,subtitle):
    st.markdown(f'<div class="section-kicker">Selected workflow</div><h2 style="margin-top:2px">{escape(title)}</h2>',unsafe_allow_html=True)
    st.caption(subtitle)


def select_product(skus,placeholder='Choose a product',key='sku_pick',filter_list=None):
    names=skus.set_index('sku')['item_name'].to_dict()
    ids=sorted(filter_list) if filter_list is not None else sorted(names)
    return st.selectbox(placeholder,ids,format_func=lambda s:f'{names.get(s,s)}  ·  {s}',key=key)


def data_workflow(store,report,today):
    panel_heading('Make my data trustworthy','Fix the biggest problems first. Nothing questionable updates stock until you approve it.')
    q=report['quality'];a,b,c,d=st.columns(4)
    a.metric('Sales not matched',f"{q['unidentified_sales_share']:.2f}%")
    b.metric('Products without cost',q['missing_cost_items'])
    c.metric('Impossible counts',q['impossible_counts'])
    d.metric('Repeated barcodes',q['duplicate_barcodes'])
    issues=report['issues'].head(20)
    st.caption('Top 20 by indicative dollar impact. Exposure estimates are used for sorting, not verified losses.')
    if issues.empty:st.success('No open data issues. Inventory recommendations are ready to review.');return
    printable=issues.rename(columns={'description':'Problem','impact_cad':'Estimated $ impacted','action':'Suggested fix'})
    st.dataframe(printable[['Problem','Estimated $ impacted','Suggested fix']],hide_index=True,use_container_width=True,
                 column_config={'Estimated $ impacted':st.column_config.NumberColumn(format='$%.2f')},height=270)
    lookup=issues.set_index('issue_id').to_dict('index')
    pick=st.selectbox('Which problem would you like to fix?',list(lookup),
                      format_func=lambda x:f"{lookup[x]['description']}  ·  {money(lookup[x]['impact_cad'])}",key='issue_select')
    item=lookup[pick];kind=item['kind']
    with st.container(border=True):
        st.markdown(f"**{escape(item['description'])}**")
        if kind=='missing_cost':
            val=st.number_input('Verified unit purchase cost (CAD)',min_value=0.01,value=3.00,step=.05,key=f'cost-{pick}')
            if st.button('Save correct cost',type='primary'):
                try:update_cost(item['sku'],val);notify('Unit cost saved. Financial recommendations recalculated.')
                except StoreError as e:st.error(str(e))
        elif kind=='duplicate_barcode':
            candidates=[v.strip() for v in item['sku'].split(',')]
            sku=st.selectbox('Choose which product barcode to correct',candidates,key='barcode-item')
            new=st.text_input('Verified new barcode',key=f'barcode-value-{sku}')
            if st.button('Fix barcode',type='primary'):
                try:update_barcode(sku,new);notify('Barcode updated; duplicate check rerun.')
                except StoreError as e:st.error(str(e))
        elif kind=='unidentified_sale':
            st.caption('Choose the real product, then record its previously unmatched sale. Historical physical balances are not silently adjusted.')
            sku=select_product(report['skus'],key='issue-map-sku')
            x,y=st.columns(2)
            if x.button('Match sale and update stock',type='primary',use_container_width=True):
                try:resolve_staged(pick,sku=sku,action='map');notify('Sale matched and recorded; stock and demand recalculated.')
                except StoreError as e:st.error(str(e))
            confirm=y.checkbox('This was not an actual sale',key='exclude-confirm')
            if y.button('Exclude incorrect record',disabled=not confirm,use_container_width=True):
                try:resolve_staged(pick,action='exclude');notify('Incorrect sale excluded with an audit note.')
                except StoreError as e:st.error(str(e))
        else:
            sku=item['sku']
            baseline=int(report['skus'].set_index('sku').loc[sku,'current_units'])
            st.write(f'System expects **{baseline} units** of **{sku}**. Physically verify the shelf or storeroom.')
            counted=st.number_input('Verified units physically present',min_value=0,step=1,value=baseline,key=f'issue-count-{pick}')
            if st.button('Correct stock count',type='primary'):
                try:
                    result=resolve_staged(pick,action='count',verified_count=counted)
                    notify(f"Count saved: {result['adjustment']:+d} unit adjustment. Inventory ledger updated.")
                except StoreError as e:st.error(str(e))


def invoice_workflow(store,report,today):
    panel_heading('Receive goods and check invoices','Pay attention to what actually arrived, not just what the invoice claims.')
    bills=store['invoices']; products=store['products'];supplier=store['suppliers'].set_index('supplier_id')
    pending=bills[bills.status=='Pending']
    if len(pending):
        st.info(f'{len(pending)} invoice(s) awaiting your review. Posting a verified invoice will update stock and costs.')
        choose=st.selectbox('Choose pending invoice',pending.invoice_id.tolist(),
          format_func=lambda iid: f"{pending.set_index('invoice_id').loc[iid,'invoice_no']}  ·  {supplier.loc[pending.set_index('invoice_id').loc[iid,'supplier_id'],'supplier_name']}",key='invoice_pick')
        invoice=pending.set_index('invoice_id').loc[choose]
        raw=store['invoice_lines'].query('invoice_id == @choose').copy().sort_values('line_no')
        if not raw.empty:
            original=raw.copy()
            raw['sku']=raw.sku.fillna('')
            raw['best_before']=raw.best_before.fillna('')
            raw['qty_received']=raw.qty_received.fillna(raw.qty_billed).astype(int)
            st.caption('Verify item matches, delivered units, cost, and best-before dates only for dated categories.')
            preview=['line_id','supplier_sku','description','sku','qty_billed','qty_received','unit_cost_cad']
            date_categories=store['policies'].set_index('category').track_dates.to_dict()
            lookup_category=products.set_index('sku').category.to_dict()
            if any(bool(date_categories.get(lookup_category.get(str(sku),''),0)) for sku in raw.sku):
                preview.append('best_before')
            product_ids=products.sku.tolist()
            with st.form('invoice_approve_form'):
                invoice_columns={
                    'sku':st.column_config.SelectboxColumn('Store SKU',options=product_ids,required=True),
                    'qty_received':st.column_config.NumberColumn('Actually received',min_value=0,step=1,required=True),
                    'unit_cost_cad':st.column_config.NumberColumn('Cost / unit CAD',min_value=.01,format='$%.2f',required=True),
                    'line_id':None,
                }
                if 'best_before' in preview:
                    invoice_columns['best_before']=st.column_config.TextColumn('Best before YYYY-MM-DD (only short-life)')
                edited=st.data_editor(raw[preview],hide_index=True,num_rows='fixed',use_container_width=True,
                    disabled=['line_id','supplier_sku','description','qty_billed'],
                    column_config=invoice_columns,key=f'invoice_editor-{choose}')
                active=store['orders'][(store['orders'].supplier_id==invoice['supplier_id'])&
                                       (store['orders'].status.isin(['Placed','Partially received']))]
                choices=['No linked purchase order']+active.order_id.tolist()
                linked=st.selectbox('Link an already placed purchase order (optional)',choices)
                confirm=st.checkbox('I checked the received quantities and costs against the delivery')
                submitted=st.form_submit_button('Confirm receipt and update inventory',type='primary')
            if submitted:
                try:
                    if not confirm:raise StoreError('Please confirm you checked the delivered quantities and costs before updating inventory.')
                    if 'best_before' not in edited.columns:edited['best_before']=''
                    post_invoice(choose,edited,order_id=None if linked==choices[0] else linked)
                    notify(f"Invoice {invoice['invoice_no']} verified and posted. Stock and costs updated, without double-counting.")
                except (StoreError,ValueError) as exc:st.error(str(exc))
            known_cost=products.set_index('sku').unit_cost_cad
            changes=[]
            for row in raw.itertuples(index=False):
                previous=known_cost.get(row.sku,float('nan'))
                if pd.notna(previous) and row.unit_cost_cad>previous*1.03:
                    changes.append(f"{row.description}: invoice {money(row.unit_cost_cad)} vs. stored {money(previous)} (+{(row.unit_cost_cad/previous-1)*100:.1f}%)")
            if changes:
                st.warning('Price increase check: '+ '; '.join(changes))
            if supplier.loc[invoice['supplier_id'],'supplier_type']=='DSD':
                recommendations=report['order_lines']
                suggested=recommendations[recommendations.supplier_id==invoice['supplier_id']].set_index('sku')
                dsd_excess=[]
                for row in raw.itertuples(index=False):
                    needed=int(suggested.loc[row.sku,'order_units']) if row.sku in suggested.index else 0
                    if int(row.qty_billed)>needed:
                        dsd_excess.append(f'{row.description}: vendor proposes {int(row.qty_billed)}, calculated order {needed}')
                if dsd_excess:st.info('Compare DSD vendor drop against stock advice: '+ '; '.join(dsd_excess))
            diff=(pd.to_numeric(raw.qty_billed,errors='coerce')-pd.to_numeric(edited.qty_received,errors='coerce')).clip(lower=0)
            if diff.sum()>0:
                st.warning(f'Potential short shipment: {int(diff.sum())} billed units not marked received. Verify the delivery before seeking a supplier credit.')
    else:st.success('All imported invoices have been reviewed.')
    with st.expander('Add a new wholesaler invoice / receipt'):
        if store['suppliers'].empty:
            st.warning('First configure suppliers under Settings & data.');return
        source=st.file_uploader('Invoice PDF, photo or electronic CSV',type=['csv','pdf','png','jpg','jpeg','webp'],key='invoice_file')
        a,b,c=st.columns(3)
        sid=a.selectbox('Supplier',store['suppliers'].supplier_id.tolist(),
                        format_func=lambda v:supplier.loc[v,'supplier_name'],key='new_invoice_supplier')
        invno=b.text_input('Invoice number',value=f'NEW-{today:%Y%m%d}',key='new_invoice_no')
        dt=c.date_input('Invoice date',value=today,key='new_invoice_date')
        if st.button('Read invoice for review',disabled=source is None):
            try:
                st.session_state.invoice_candidate=read_invoice_attachment(source.getvalue(),source.name,
                              sid,invno,dt.isoformat())
                st.session_state.invoice_source_name=source.name
            except Exception as e:st.error(str(e))
        if st.session_state.get('invoice_candidate') is not None:
            candidate=st.session_state.invoice_candidate
            if candidate.empty:
                st.warning('The invoice layout was not recognized reliably. Enter the lines manually below using the editable template. No stock has changed.')
                candidate=pd.DataFrame([{'invoice_no':invno,'invoice_date':dt.isoformat(),'supplier_id':sid,
                    'line_no':1,'supplier_sku':'','description':'','qty_billed':1,
                    'qty_received':1,'unit_cost_cad':1.0,'best_before':''}])
            st.caption('Edit every extracted line. Reading PDFs and photos is assisted, not guaranteed; posting always requires a separate verification step.')
            entered=st.data_editor(candidate,num_rows='dynamic',hide_index=True,use_container_width=True,key='invoice_extract_editor')
            if st.button('Save as pending invoice',type='primary'):
                try:
                    copied=entered.copy()
                    copied['invoice_no']=invno;copied['invoice_date']=dt.isoformat();copied['supplier_id']=sid
                    copied['line_no']=range(1,len(copied)+1)
                    n=import_invoice(copied,source=st.session_state.get('invoice_source_name','Manual entry'))
                    st.session_state.invoice_candidate=None
                    notify(f'{n} line(s) saved for review. No stock added until the invoice is confirmed.')
                except (ValueError,StoreError) as e:st.error(str(e))
    with st.expander('Previously received invoices'):
        history=bills[bills.status!='Pending']
        if history.empty:st.caption('No invoices confirmed yet.')
        else:st.dataframe(history[['invoice_no','supplier_id','invoice_date','status','order_id']],hide_index=True,use_container_width=True)


def shelf_count_workflow(store,report,today):
    panel_heading('Check shelves in five minutes','A missing sale can mean an empty shelf even when your records show stock.')
    silent=report['silent']
    if len(silent):
        st.warning(f'{len(silent)} possible silent stockout(s). These are shelf-check suggestions, not confirmed lost sales.')
        st.dataframe(silent[['item_name','recorded_units','normally_per_day','days_without_sales','reason']],hide_index=True,use_container_width=True,
            column_config={'normally_per_day':st.column_config.NumberColumn('Normally sold per day',format='%.1f')},height=170)
    else:st.success('No unusually silent products detected in the latest complete sales days.')
    st.subheader("Today's suggested 10-item count")
    shortlist=report['counts']
    if shortlist.empty:st.success('Today’s proposed checks are complete.');return
    st.dataframe(shortlist[['item_name','current_units','count_reason']],hide_index=True,use_container_width=True,height=235)
    st.caption('Use a USB/Bluetooth barcode scanner that types into the field, a mobile scanner keyboard, or enter the SKU manually. The phone and computer must share a secure local connection.')
    typed=st.text_input('Scan or enter barcode / SKU (optional)',key='scanned_value')
    with st.expander('Optional: scan with a phone or computer camera'):
        st.caption('Camera barcode decoding is optional. You can always type the code or use a scanner that acts like a keyboard.')
        photo=st.camera_input('Take a close-up of the barcode',key='barcode-camera')
        if photo is not None:
            try:
                from pyzbar.pyzbar import decode as decode_barcodes
                from PIL import Image
                from io import BytesIO as PhotoBytes
                decoded=decode_barcodes(Image.open(PhotoBytes(photo.getvalue())))
                if decoded:
                    typed=decoded[0].data.decode('ascii',errors='ignore')
                    st.success(f'Scanned: {typed}')
                else:st.warning('Barcode not recognized. Try better lighting or enter the number manually.')
            except Exception:
                st.warning('Camera decoding is not available on this device. Please type the barcode or use a paired scanner.')
    allproducts=store['products']
    scanned=allproducts[(allproducts.sku.astype(str)==typed.strip())|(allproducts.barcode.fillna('').astype(str)==typed.strip())] if typed.strip() else pd.DataFrame()
    if typed.strip() and scanned.empty:st.warning('Barcode not recognized. Choose the product by name below.')
    default_sku=scanned.iloc[0].sku if len(scanned)==1 else None
    options=shortlist.sku.tolist()
    if default_sku and default_sku not in options:options=[default_sku]+options
    initial=options.index(default_sku) if default_sku in options else 0
    sku=st.selectbox('Product to count',options,index=initial,
            format_func=lambda x:f"{allproducts.set_index('sku').loc[x,'item_name']}  ·  {x}",key='count-sku')
    predicted=int(report['skus'].set_index('sku').loc[sku,'current_units'])
    st.write(f'System stock: **{predicted} units**')
    qty=st.number_input('Units you actually counted',min_value=0,value=predicted,step=1,key=f'count-actual-{sku}')
    note=st.text_input('Count note (optional)',placeholder='Checked shelf and storage',key=f'count-note-{sku}')
    if st.button('Save verified count',type='primary'):
        try:
            pending=store['staged_issues']
            issue=pending[(pending.sku==sku)&(pending.issue_type=='impossible_count')&(pending.status=='open')]
            result=record_count(sku,qty,today.isoformat(),note,issue_id=issue.iloc[0].issue_id if len(issue) else None)
            notify(f"Count saved: {result['previous']} recorded, {result['counted']} counted, {result['adjustment']:+d} unit change.")
        except StoreError as e:st.error(str(e))


def order_workflow(store,report,today):
    panel_heading('Build the next supplier order','Suggested units are grouped by supplier and rounded to full cases. The owner approves every order.')
    lines=report['order_lines']
    suppliers=store['suppliers'].set_index('supplier_id')
    if lines.empty:st.success('No new orders recommended at present.')
    else:
        grouped=lines.groupby(['supplier_id','supplier_name'],as_index=False).agg(
            products=('sku','size'),units=('order_units','sum'),estimated_cost_cad=('order_cost_cad','sum'),
            missing_costs=('missing_cost','sum'))
        st.dataframe(grouped[['supplier_name','products','units','estimated_cost_cad','missing_costs']],
                     hide_index=True,use_container_width=True)
        sid=st.selectbox('Which supplier are you preparing an order for?',sorted(lines.supplier_id.unique()),
            format_func=lambda v:suppliers.loc[v,'supplier_name'],key='order_supplier')
        subset=lines[lines.supplier_id==sid].copy()
        vendor=suppliers.loc[sid]
        amount=float(subset.order_cost_cad.sum())
        st.caption(f"{vendor.supplier_type} supplier  ·  Order day(s): {vendor.order_weekdays} (0=Mon)  ·  "
                   f"Cutoff {vendor.order_cutoff}  ·  Expected delivery {subset.iloc[0].delivery_day}  ·  "
                   f"Minimum {money(vendor.minimum_order_cad)}")
        if any(subset.missing_cost):st.warning('Some products have no verified cost. Fix them in Data Health before placing orders.')
        if amount<float(vendor.minimum_order_cad):
            st.warning(f'Estimated order {money(amount)} is below the supplier minimum of {money(vendor.minimum_order_cad)}. Keep a draft until the minimum is met.')
        with st.form('make_order_form'):
            table=st.data_editor(subset[['sku','item_name','order_units','case_pack','unit_cost_cad','order_cost_cad']],
                        hide_index=True,num_rows='fixed',use_container_width=True,
                        disabled=['sku','item_name','case_pack','unit_cost_cad','order_cost_cad'],
                        column_config={'order_units':st.column_config.NumberColumn('Order units',min_value=0,step=1),
                                       'unit_cost_cad':st.column_config.NumberColumn('CAD/unit',format='$%.2f'),
                                       'order_cost_cad':st.column_config.NumberColumn('Est. line cost',format='$%.2f')},
                        key=f'order_qty_edit-{sid}')
            ready=st.form_submit_button('Create supplier order draft',type='primary')
        if ready:
            try:
                if table.unit_cost_cad.isna().any():raise StoreError('Enter missing costs first in Data Health.')
                qty=table[table.order_units.astype(int)>0]
                if qty.empty:raise StoreError('Set at least one quantity above zero.')
                n=create_order(sid,qty.to_dict('records'),subset.iloc[0].delivery_day or today.isoformat(),today.isoformat())
                notify(f'Draft {n} created for {vendor.supplier_name}. No inventory has been added.')
            except (StoreError,ValueError) as e:st.error(str(e))
    drafts=store['orders'].sort_values('created_date',ascending=False)
    if len(drafts):
        st.subheader('Your purchase orders')
        st.dataframe(drafts[['order_id','supplier_id','delivery_date','status']],hide_index=True,use_container_width=True,height=170)
        oid=st.selectbox('Select an order',drafts.order_id.tolist(),key='order_review')
        selected=drafts.set_index('order_id').loc[oid]
        pieces=store['order_lines'][store['order_lines'].order_id==oid].merge(store['products'][['sku','item_name']],on='sku',how='left')
        st.dataframe(pieces[['item_name','qty_ordered','qty_received','case_pack','unit_cost_cad']],hide_index=True,use_container_width=True,height=180)
        po_pdf=purchase_order_pdf(selected.to_dict(),pieces,suppliers.loc[selected.supplier_id,'supplier_name'],store['meta'].get('store_name','My store'))
        left,mid,right=st.columns(3)
        left.download_button('↓ Purchase order PDF',po_pdf,file_name=f'{oid}.pdf',mime='application/pdf',use_container_width=True)
        if selected.status=='Draft':
            if mid.button('Approve & mark placed',type='primary',use_container_width=True):
                try:change_order_status(oid,'Placed');notify(f'{oid} marked placed. Stock only increases when delivery is verified.')
                except StoreError as e:st.error(str(e))
            if right.button('Cancel this draft',use_container_width=True):
                try:change_order_status(oid,'Cancelled');notify('Draft order cancelled.')
                except StoreError as e:st.error(str(e))
        elif selected.status in ('Placed','Partially received'):
            st.caption('Waiting for confirmed delivery. Link this PO when approving its supplier invoice.')
    if not lines.empty:
        st.download_button('↓ Suggested orders CSV',csvbytes(lines),file_name='stockpilot_supplier_recommendations.csv',mime='text/csv')


def expiry_workflow(store,report,today):
    panel_heading('Prevent waste & recover stock value','Track dates only for short-life products, rotate older batches, and prepare practical discount labels.')
    lots=report['lots']
    if lots.empty:st.info('No dated products. Turn on date tracking only for relevant categories in Settings.');return
    soon=lots[(lots.days_left<=7)&(lots.remaining_units>0)]
    st.subheader('Rotate these dated batches')
    if soon.empty:st.success('No batches coming up for date review.')
    else:
        st.dataframe(soon[['item_name','best_before','days_left','remaining_units','estimated_at_risk_units']],
            hide_index=True,use_container_width=True,height=210)
    st.caption('Batch quantities are estimated by first-expiring-first-out movement because ordinary POS sales do not identify the exact lot. Confirm the physical batch before discounting or discarding.')
    opportunities=report['markdowns']
    if not opportunities.empty:
        st.subheader('Suggested reduced-price labels')
        display=opportunities.copy()
        display['discount_percent']=(display['discount_pct']*100).round(0).astype(int)
        st.dataframe(display[['item_name','days_left','remaining_units','estimated_at_risk_units','discount_percent','suggested_price_cad']],
                hide_index=True,use_container_width=True,height=210)
        bylot=opportunities.set_index('lot_id')
        lot=st.selectbox('Choose batch to label',opportunities.lot_id.tolist(),
              format_func=lambda v:f"{bylot.loc[v,'item_name']}  ·  {bylot.loc[v,'days_left']} days remaining",key='markdown-lot')
        proposed=bylot.loc[lot]
        pct=st.number_input('Discount to prepare (%)',min_value=1,max_value=80,
              value=int(round(proposed.discount_pct*100)),step=5,key=f'markdown-pct-{lot}')
        max_allowed=float(store['policies'].set_index('category').loc[proposed.category,'max_markdown_pct'])*100
        st.caption(f'Category maximum: {max_allowed:.0f}%  ·  Suggested label price at {pct}%: {money(proposed.old_price_cad*(1-pct/100))}')
        units=st.number_input('How many verified units to label?',min_value=1,max_value=int(proposed.remaining_units),
                value=max(1,int(proposed.remaining_units)),key=f'markdown-qty-{lot}')
        agreed=st.checkbox('I will update/verify this selling price in my POS before applying the label',key='markdown-ack')
        if st.button('Prepare reduced-price labels',type='primary',disabled=not agreed):
            try:
                if pct>max_allowed:raise StoreError(f'Discount exceeds this category limit of {max_allowed:.0f}%.')
                mid=prepare_markdown(proposed.sku,lot,pct/100,units,today.isoformat())
                notify(f'Label group {mid} saved. Verify POS price before printing or applying labels.')
            except StoreError as e:st.error(str(e))
    if len(opportunities):
        export=opportunities[['sku','item_name','remaining_units','estimated_at_risk_units',
                              'suggested_price_cad','best_before']].copy()
        st.download_button('↓ Surplus listing suggestions CSV',csvbytes(export),
            file_name='StockPilot_surplus_review.csv',mime='text/csv')
        st.caption('For manual review and approved surplus channels. Not automatically published to any marketplace.')
    st.subheader('Print approved labels')
    recorded=store['markdowns']
    if len(recorded):
        labeled=recorded.merge(store['products'][['sku','item_name']],on='sku',how='left')
        label_pdf=make_label_pdf(labeled.to_dict('records'),store['meta'].get('store_name','My store'))
        st.download_button('↓ Print reduced-price labels (PDF)',label_pdf,file_name='StockPilot_reduced_price_labels.pdf',mime='application/pdf')
        st.caption('Labels are preparation artifacts, not changes to the POS system.')
    st.divider()
    st.subheader('Record donation, waste or surplus sale')
    eligible=report['skus'][report['skus'].current_units>0]
    if eligible.empty:st.info('No available inventory to record.');return
    a,b,c=st.columns(3)
    sku=a.selectbox('Product',eligible.sku.tolist(),format_func=lambda x:eligible.set_index('sku').loc[x,'item_name'],key='disp-sku')
    kind=b.selectbox('What happened?', ['donation','waste','surplus_sale'],format_func=lambda v:{'donation':'Donated','waste':'Thrown away','surplus_sale':'Sold as surplus'}[v],key='disp-kind')
    onhand=int(eligible.set_index('sku').loc[sku,'current_units'])
    qty=c.number_input('Confirmed units',min_value=1,max_value=max(1,onhand),value=1,key='disp-qty')
    recovered=0.0
    if kind=='surplus_sale':recovered=st.number_input('Actual selling price per unit (CAD)',min_value=0.01,value=1.50,step=.25,key='disp-price')
    lot_choice=None
    possible_lots=report['lots'][(report['lots'].sku==sku)&(report['lots'].remaining_units>0)] if len(report['lots']) else pd.DataFrame()
    if len(possible_lots):
        options=['Not a specific lot']+possible_lots.lot_id.tolist()
        lot_pick=st.selectbox('Which verified batch is leaving? (optional)',options,key='disp-lot')
        if lot_pick!=options[0]:
            lot_choice=lot_pick
            available_lot=int(possible_lots.set_index('lot_id').loc[lot_choice,'remaining_units'])
            st.caption(f'Estimated units in this batch: {available_lot}. Verify the physical quantity.')
    agree=st.checkbox('These units have physically left the store or been sold',key='disp-confirm')
    if st.button('Record confirmed outcome',type='primary',disabled=not agree):
        try:
            if lot_choice and qty>available_lot:raise StoreError('Quantity exceeds remaining estimated units for the chosen lot. Verify stock first.')
            dispose_stock(sku,qty,kind,today.isoformat(),recovered,lot_id=lot_choice)
            notify('Confirmed movement recorded. Current inventory and financial records updated.')
        except StoreError as e:st.error(str(e))
    st.caption('Selling or donating food requires appropriate quality and safety checks. No marketplace integration or automatic disposal.')


def margin_workflow(store,report,today):
    panel_heading('Protect profit on every product','Supplier costs and retail prices are compared with category targets. All proposed price changes need approval.')
    candidates=report['margins']
    if candidates.empty:st.success('All products with known costs are within the current margin guardrails.');return
    st.dataframe(candidates[['item_name','current_price_cad','unit_cost_cad','margin_now_pct',
                             'target_margin_pct','suggested_price_cad','monthly_uplift_if_volume_same']],
           hide_index=True,use_container_width=True,height=290)
    st.caption('Monthly upside assumes exactly the same sales volume after repricing. It is not guaranteed incremental profit or a competitor price check.')
    sku=st.selectbox('Choose a price to review',candidates.sku.tolist(),
                     format_func=lambda x:candidates.set_index('sku').loc[x,'item_name'],key='price-sku')
    row=candidates.set_index('sku').loc[sku]
    st.write(f"Current **{money(row.current_price_cad)}**, cost **{money(row.unit_cost_cad)}**, margin **{row.margin_now_pct:.1f}%**.  "
             f"Target **{row.target_margin_pct:.1f}%**.")
    if row.price_sensitive:
        st.warning('This is a price-sensitive staple. Recommended increases are capped conservatively; check local prices before approving.')
    new_price=st.number_input('New regular retail price (CAD)',min_value=.01,value=float(row.suggested_price_cad),step=.05,key=f'price-new-{sku}')
    margin=(new_price-row.unit_cost_cad)/new_price*100
    st.caption(f'Projected margin at that price: {margin:.1f}%  ·  Previous POS prices will not update automatically.')
    confirm=st.checkbox('I will review the market price and update the POS when changing this price',key='price-check')
    if st.button('Approve new regular price',type='primary',disabled=not confirm):
        try:
            set_price(sku,new_price,today.isoformat(),'Owner-approved regular price change')
            notify(f'New store-catalog price {money(new_price)} recorded for {sku}. Make the matching POS change.')
        except StoreError as e:st.error(str(e))
    if len(store['price_changes']):
        with st.expander('Recent approved price changes'):
            st.dataframe(store['price_changes'][['date','sku','old_price_cad','new_price_cad']],hide_index=True,use_container_width=True)


def settings_workflow(store,report,today):
    panel_heading('Store settings & example data','Set practical rules for one store. Category policies can always be changed.')
    st.subheader('Category stock rules')
    pol=store['policies'];categories=pol.category.tolist()
    selected=st.selectbox('Category to adjust',categories,key='settings-cat')
    p=pol.set_index('category').loc[selected]
    with st.form('policy_form'):
        a,b,c,d=st.columns(4)
        low=a.number_input('Low below (days)',min_value=1,value=int(p.low_days),step=1)
        target=b.number_input('Ideal cover (days)',min_value=2,value=int(p.target_days),step=1)
        high=c.number_input('Too much above (days)',min_value=3,value=int(p.high_days),step=1)
        lead=d.number_input('Supplier lead time (days)',min_value=0,max_value=21,value=int(p.lead_days),step=1)
        e,f,g,h=st.columns(4)
        margin=e.number_input('Goal gross margin (%)',min_value=5,max_value=80,value=int(round(float(p.target_margin)*100)))
        track=f.checkbox('Ask for best-before dates',value=bool(p.track_dates))
        silent=g.number_input('Zero-sales alert after (days)',min_value=1,max_value=10,value=int(p.silent_zero_days))
        markdown=h.number_input('Maximum discount (%)',min_value=1,max_value=80,value=int(round(float(p.max_markdown_pct)*100)))
        clicked=st.form_submit_button('Save category rules',type='primary')
    if clicked:
        try:
            set_policy(selected,{'low_days':low,'target_days':target,'high_days':high,
                 'lead_days':lead,'target_margin':margin/100,'track_dates':int(track),
                 'silent_zero_days':silent,'max_markdown_pct':markdown/100})
            notify('Category policy updated. Exceptions and purchase recommendations recalculated.')
        except StoreError as e:st.error(str(e))
    st.subheader('Supplier delivery & minimums')
    if len(store['suppliers']):
        sup=store['suppliers'].set_index('supplier_id')
        sid=st.selectbox('Supplier to adjust',sup.index.tolist(),
             format_func=lambda v:sup.loc[v,'supplier_name'],key='settings-supplier')
        v=sup.loc[sid]
        with st.form('supplier_form'):
            u,w,x,y=st.columns(4)
            o=u.text_input('Ordering weekdays (0=Mon)',value=str(v.order_weekdays))
            d=w.text_input('Delivery weekdays (0=Mon)',value=str(v.delivery_weekdays))
            cutoff=x.text_input('Order cutoff (HH:MM)',value=str(v.order_cutoff))
            s_lead=y.number_input('Supplier delivery lead (days)',0,21,value=int(v.lead_days))
            minimum=st.number_input('Minimum supplier order (CAD)',min_value=0.0,value=float(v.minimum_order_cad),step=25.)
            save=st.form_submit_button('Save supplier schedule',type='primary')
        if save:
            try:
                set_supplier(sid,{'order_weekdays':o,'delivery_weekdays':d,'order_cutoff':cutoff,
                                   'lead_days':s_lead,'minimum_order_cad':minimum})
                notify('Supplier schedule updated. Ordering recommendations recalculated.')
            except (StoreError,ValueError) as e:st.error(str(e))
    with st.expander('Add a new supplier'):
        with st.form('add_supplier_form'):
            a,b=st.columns(2)
            new_id=a.text_input('Unique supplier ID',value='MY-SUP-01')
            new_name=b.text_input('Supplier business name',value='')
            new_type=st.selectbox('Supplier type',['Wholesale','DSD','Cash & Carry'])
            x,y,z=st.columns(3)
            new_order=x.text_input('Order days (0=Mon)',value='0,3')
            new_deliver=y.text_input('Delivery days (0=Mon)',value='2,5')
            new_cutoff=z.text_input('Cutoff HH:MM',value='15:00')
            x,y=st.columns(2)
            new_min=x.number_input('Minimum order CAD',min_value=0.0,value=0.0,step=25.0)
            new_lead=y.number_input('Lead time days',min_value=0,max_value=21,value=2)
            if st.form_submit_button('Add supplier',type='primary'):
                try:
                    add_supplier(new_id,new_name,new_type,new_order,new_deliver,new_cutoff,new_min,new_lead)
                    notify('Supplier added. Assign products to it in the section below.')
                except (StoreError,ValueError) as e:st.error(str(e))
    st.subheader('Assign products to suppliers')
    st.caption('Needed to turn stock advice into supplier-ready orders. Add or correct the code and case pack for any product.')
    if len(store['suppliers']):
        a,b=st.columns(2)
        with a:
            map_sku=select_product(report['skus'],key='map-supplier-sku')
        with b:
            map_sid=st.selectbox('Preferred supplier',store['suppliers'].supplier_id.tolist(),
                format_func=lambda v:store['suppliers'].set_index('supplier_id').loc[v,'supplier_name'],key='map-supplier-name')
        prior=store['supplier_items'][(store['supplier_items'].sku==map_sku)&(store['supplier_items'].supplier_id==map_sid)]
        preferred=prior.sort_values('preferred',ascending=False).iloc[0] if len(prior) else None
        with st.form('supplier_item_form'):
            supplier_code=st.text_input('Code this supplier uses',value=str(preferred.supplier_sku) if preferred is not None else map_sku)
            pack=st.number_input('Units per case',min_value=1,value=int(preferred.case_pack) if preferred is not None else 1,step=1)
            if st.form_submit_button('Save product-to-supplier match',type='primary'):
                try:
                    set_supplier_item(map_sku,map_sid,supplier_code,pack)
                    notify('Preferred supplier and case size saved. Ordering advice recalculated.')
                except StoreError as e:st.error(str(e))
    st.subheader('Download complete demonstration data')
    st.caption('These are the reproducible synthetic files used for onboarding and testing. For current store changes, export the audit views below.')
    demo=dataset(today)
    options={
       'Product list':'products','Supplier list':'suppliers','Supplier-to-item mapping':'supplier_items',
       'Category policies':'category_policies','6-month sales lines':'sales_history',
       '6-month receipt lines':'purchases_history','6-month daily stock':'inventory_history',
       'Expiry opening batches':'opening_lots','Invoice examples':'invoice_lines_example',
       'Sample imperfect records':'data_quality_examples','Next-day sales example':'daily_sales_example',
       'Next-day received purchases':'daily_purchases_example',
    }
    for row in [list(options.items())[0:4],list(options.items())[4:8],list(options.items())[8:12]]:
        cols=st.columns(4)
        for c,(label,key) in zip(cols,row):
            c.download_button('↓ '+label,csvbytes(demo[key]),file_name=key+'.csv',mime='text/csv',
                              use_container_width=True,key=f'example-download-{key}')
    with st.expander('Export this store’s current audit records'):
        for table in ['products','movements','counts','invoices','orders','order_lines','lots','markdowns','price_changes','staged_issues']:
            st.download_button('↓ '+table+'.csv',csvbytes(store[table]),file_name=f'current_{table}.csv',mime='text/csv',key='audit-'+table)


def inventory_overview(store,report,today):
    st.markdown('<div class="section-bar"></div><h2>Inventory health by category</h2>',unsafe_allow_html=True)
    st.caption('See both low and excess stock in the same category. Select a category to see the items behind each warning.')
    cats=report['categories'].copy()
    statuses={'Mixed':'Low + Excess','Understock':'Running low','Overstock':'Too much','Healthy':'Looking good'}
    cats['health']=cats.health.map(statuses)
    st.dataframe(cats[['category','health','understock','overstock','urgent','purchase_cad','excess_cad']].rename(
        columns={'category':'Category','health':'Condition','understock':'Low items','overstock':'Excess items',
                 'urgent':'Urgent','purchase_cad':'Purchase cost CAD','excess_cad':'Excess stock CAD'}),
        hide_index=True,use_container_width=True,height=410)
    cat=st.selectbox('Look inside a category',report['categories'].category.tolist(),key='drill-cat')
    item=report['skus'][report['skus'].category==cat].copy().sort_values(['critical','status','days_cover'],ascending=[False,True,True])
    shown=item[['sku','item_name','status','current_units','daily_units','days_cover','suggested_order_units',
                'excess_units','unit_cost_cad']].rename(columns={
                    'sku':'SKU','item_name':'Product','status':'Condition','current_units':'On hand',
                    'daily_units':'Sales/day','days_cover':'Days left','suggested_order_units':'Suggested buy',
                    'excess_units':'Too many units','unit_cost_cad':'Cost each CAD'})
    shown['Days left']=shown['Days left'].map(lambda v:'No sales' if pd.isna(v) or math.isinf(float(v)) else f'{float(v):.1f}')
    st.dataframe(shown,hide_index=True,use_container_width=True,height=210)
    sku=select_product(item,key='drill-sku')
    point=item.set_index('sku').loc[sku]
    with st.container(border=True):
        x,y=st.columns([1,1])
        with x:
            st.markdown(f'**{escape(point.item_name)}** · {escape(point.status)}')
            st.write(point.diagnostic)
            if point.suggested_order_units>0:
                st.success(f'Consider ordering **{point.suggested_order_units} units** ({money(point.suggested_order_cost_cad)}). Supplier delivery: {point.next_delivery_day}.')
            if point.excess_units>0:
                st.warning(f'About **{point.excess_units} units** above the category maximum ({money(point.excess_value_cad)} at cost). Pause buying.')
            if pd.isna(point.unit_cost_cad):st.error('Purchase cost is missing. Fix in Data Health before trusting financial recommendations.')
        with y:
            begin=(today-timedelta(days=30)).isoformat()
            old=store['inventory_history']
            chart=old[(old.sku==sku)&(old.date>=begin)].copy()
            if not chart.empty:
                fig=go.Figure()
                fig.add_trace(go.Scatter(x=chart.date,y=chart.closing_stock_units,mode='lines',
                    name='Closing units',line={'color':'#176a54','width':3}))
                fig.update_layout(height=220,margin={'l':5,'r':5,'b':20,'t':20},
                    paper_bgcolor='rgba(0,0,0,0)',plot_bgcolor='rgba(0,0,0,0)',
                    showlegend=False,yaxis_title='Stock units',xaxis_title=None)
                st.plotly_chart(fig,use_container_width=True,key='trend-'+sku)
            else:st.caption('A stock history chart will appear after historical import.')
    a,b=st.columns(2)
    a.download_button('↓ SKU inventory diagnostics',csvbytes(report['skus']),file_name='stockpilot_sku_diagnostics.csv',mime='text/csv',use_container_width=True)
    b.download_button('↓ Category health summary',csvbytes(report['categories']),file_name='stockpilot_category_health.csv',mime='text/csv',use_container_width=True)


def dashboard(store,report,today):
    st.markdown('<div class="eyebrow">SINGLE-STORE DAILY DECISION DESK</div>',unsafe_allow_html=True)
    st.markdown('<div class="headline">Good morning. Here’s what needs attention.</div>',unsafe_allow_html=True)
    baseline=store['meta'].get('baseline_date','')
    completed=store['meta'].get('last_completed_sales_day','')
    st.markdown(f'<div class="subtitle">{escape(store["meta"].get("store_name","My Store"))} · {today.strftime("%A, %d %B %Y")} '
                f'· Last complete sales day: {escape(completed)} · Initial stock baseline: {escape(baseline)}</div>',unsafe_allow_html=True)
    render_flash()
    summary=report['summary']
    cols=st.columns(6,gap='small')
    metrics=[
        ('Data health',f"{summary['data_score']}/100",f"{report['quality']['open_issues']} things to fix"),
        ('Suggested orders',money(summary['purchase_budget_cad']),f"{len(report['order_lines'])} items to review"),
        ('Check shelf',f"{summary['silent_count']} items",'Unusual zero-sales patterns'),
        ('Inventory above target',money(summary['excess_value_cad']),'Cash tied up above policy'),
        ('Short-life stock at risk',money(summary['expiring_cost_cad']),'Estimated, verify batches'),
        ('Margin opportunities',money(summary['margin_opportunity_cad']),'Monthly estimate, before demand response'),
    ]
    for col,(label,value,desc) in zip(cols,metrics):
        with col:
            st.metric(label,value)
            st.caption(desc)
    st.write('')
    st.markdown('### Today’s next steps')
    st.caption('Pick one action. Complete it here, then return to the dashboard. All actions require your approval.')
    actions=[
      ('Data fixes','Fix data problems',f"{report['quality']['open_issues']} open · top 20 ranked by impact",'🧹'),
      ('Invoices','Receive and check bills',f"{summary['pending_invoices']} invoice(s) to confirm",'🧾'),
      ('Shelf counts','Check suspicious shelves',f"{summary['silent_count']} silent items · {len(report['counts'])} suggested counts",'🔎'),
      ('Supplier orders','Prepare supplier orders',f"{len(report['order_lines'])} suggested product lines",'🚚'),
      ('Expiry & discounts','Rotate / discount dated stock',f"{len(report['markdowns'])} batch reviews",'🏷️'),
      ('Price & profit','Review prices and margins',f"{len(report['margins'])} price proposals",'📈'),
      ('Settings & data','Change store rules','Leads, category limits & supplier delivery days','⚙️'),
    ]
    for row in [actions[:4],actions[4:]]:
        columns=st.columns(4,gap='small')
        for col,(key,title,desc,emoji) in zip(columns,row):
            with col:
                st.markdown(f'<div class="action-card"><div class="action-title">{emoji} {escape(title)}</div><div class="action-meta">{escape(desc)}</div></div>',unsafe_allow_html=True)
                if st.button('Open →',key=f'action-{key}',use_container_width=True,
                             type='primary' if st.session_state.get('focus')==key else 'secondary'):
                    st.session_state.focus=key;st.rerun()
    with st.container(border=True):
        focus=st.session_state.get('focus','Data fixes')
        if focus=='Data fixes':data_workflow(store,report,today)
        elif focus=='Invoices':invoice_workflow(store,report,today)
        elif focus=='Shelf counts':shelf_count_workflow(store,report,today)
        elif focus=='Supplier orders':order_workflow(store,report,today)
        elif focus=='Expiry & discounts':expiry_workflow(store,report,today)
        elif focus=='Price & profit':margin_workflow(store,report,today)
        elif focus=='Settings & data':settings_workflow(store,report,today)
        else:data_workflow(store,report,today)
    inventory_overview(store,report,today)
    with st.expander('What has actually been recorded? (This month)'):
        first=today.replace(day=1).isoformat()
        movements=store['movements']
        actual=movements[(movements.date>=first)&(movements.date<=today.isoformat())].copy()
        recovered=(actual.loc[actual.kind=='surplus_sale','units'] *
                   actual.loc[actual.kind=='surplus_sale','unit_price_cad']).sum() if len(actual) else 0
        discarded=actual[actual.kind=='waste']
        donated=actual[actual.kind=='donation']
        unit_cost=store['products'].set_index('sku').unit_cost_cad
        waste_value=sum(int(r.units)*float(unit_cost.get(r.sku)) for r in discarded.itertuples(index=False)
                        if pd.notna(unit_cost.get(r.sku)))
        c1,c2,c3=st.columns(3)
        c1.metric('Confirmed surplus sales',money(recovered))
        c2.metric('Recorded waste at cost',money(waste_value))
        c3.metric('Donated units',int(donated.units.sum()) if len(donated) else 0)
        st.caption('Recorded events only. Potential avoided sales losses, predicted margin changes and unverified supplier credits are not included as realized profit.')
    st.markdown('<p style="font-size:11px;color:#8da198;margin-top:30px;text-align:center">StockPilot V2 · Local single-store demonstration · No AI assistant · No automatic supplier ordering · CAD values exclude tax unless stated.</p>',unsafe_allow_html=True)


def main():
    login()
    today=local_now().date()
    try:
        if not installed():seed_demo(today=today)
        store=load()
        report=analyze(store,as_of=today,now_hour=local_now().hour,now_minute=local_now().minute)
    except Exception as exc:
        st.error('Store data could not be loaded safely.');st.exception(exc);st.stop()
    sidebar(store,report,today)
    dashboard(store,report,today)


if __name__=='__main__':
    main()
