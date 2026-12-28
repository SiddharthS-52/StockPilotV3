"""SQLite store for one shop, with verified inventory movements and idempotent imports."""
from __future__ import annotations

import math
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import pandas as pd
from .config import CATEGORIES, SUPPLIERS
from .synthetic import dataset

ROOT = Path(__file__).resolve().parent.parent
DB_DEFAULT = ROOT / 'data' / 'stockpilot_v2.sqlite3'


class StoreError(ValueError):
    pass


def db_path() -> Path:
    return Path(os.getenv('STOCKPILOT_DB_PATH', str(DB_DEFAULT))).expanduser()


@contextmanager
def connect(path=None):
    p = Path(path or db_path())
    p.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(str(p), timeout=30)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.execute('PRAGMA busy_timeout=30000')
    try: yield c
    finally: c.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
 sku TEXT PRIMARY KEY, item_name TEXT NOT NULL, category TEXT NOT NULL,
 barcode TEXT, unit TEXT NOT NULL DEFAULT 'each', unit_price_cad REAL NOT NULL CHECK(unit_price_cad>0),
 unit_cost_cad REAL, price_sensitive INTEGER NOT NULL DEFAULT 0,
 tax_class TEXT NOT NULL DEFAULT 'Review GST/HST');
CREATE TABLE IF NOT EXISTS suppliers (
 supplier_id TEXT PRIMARY KEY, supplier_name TEXT NOT NULL, supplier_type TEXT NOT NULL,
 order_weekdays TEXT NOT NULL, delivery_weekdays TEXT NOT NULL,
 order_cutoff TEXT NOT NULL, minimum_order_cad REAL NOT NULL,
 lead_days INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS supplier_items (
 supplier_id TEXT NOT NULL, supplier_sku TEXT NOT NULL, sku TEXT NOT NULL,
 case_pack INTEGER NOT NULL CHECK(case_pack>0), last_case_cost_cad REAL,
 preferred INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(supplier_id,supplier_sku), FOREIGN KEY(sku) REFERENCES products(sku));
CREATE TABLE IF NOT EXISTS policies (
 category TEXT PRIMARY KEY, low_days INTEGER NOT NULL, target_days INTEGER NOT NULL,
 high_days INTEGER NOT NULL, lead_days INTEGER NOT NULL,
 target_margin REAL NOT NULL, track_dates INTEGER NOT NULL,
 silent_zero_days INTEGER NOT NULL, max_markdown_pct REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inventory_history (
 date TEXT NOT NULL, sku TEXT NOT NULL, opening_stock_units INTEGER NOT NULL,
 closing_stock_units INTEGER NOT NULL, PRIMARY KEY(date,sku));
CREATE TABLE IF NOT EXISTS baseline (
 sku TEXT PRIMARY KEY, date TEXT NOT NULL, closing_units INTEGER NOT NULL CHECK(closing_units>=0),
 FOREIGN KEY(sku) REFERENCES products(sku));
CREATE TABLE IF NOT EXISTS movements (
 movement_id TEXT PRIMARY KEY, date TEXT NOT NULL, sku TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('sale','receipt','adjustment','waste','donation','surplus_sale')),
 units INTEGER NOT NULL, unit_price_cad REAL, unit_cost_cad REAL,
 source TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', supplier_id TEXT,
 FOREIGN KEY(sku) REFERENCES products(sku));
CREATE INDEX IF NOT EXISTS idx_moves_sku_date ON movements(sku,date);
CREATE TABLE IF NOT EXISTS lots (
 lot_id TEXT PRIMARY KEY, sku TEXT NOT NULL, received_date TEXT NOT NULL,
 best_before TEXT NOT NULL, starting_units INTEGER NOT NULL CHECK(starting_units>=0),
 source_ref TEXT NOT NULL, FOREIGN KEY(sku) REFERENCES products(sku));
CREATE TABLE IF NOT EXISTS movement_lots (
 movement_id TEXT NOT NULL, lot_id TEXT NOT NULL, units INTEGER NOT NULL,
 PRIMARY KEY(movement_id,lot_id), FOREIGN KEY(movement_id) REFERENCES movements(movement_id),
 FOREIGN KEY(lot_id) REFERENCES lots(lot_id));
CREATE TABLE IF NOT EXISTS invoices (
 invoice_id TEXT PRIMARY KEY, supplier_id TEXT NOT NULL, invoice_no TEXT NOT NULL,
 invoice_date TEXT NOT NULL, source_name TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'Pending', order_id TEXT,
 UNIQUE(supplier_id,invoice_no));
CREATE TABLE IF NOT EXISTS invoice_lines (
 line_id TEXT PRIMARY KEY, invoice_id TEXT NOT NULL, line_no INTEGER NOT NULL,
 supplier_sku TEXT NOT NULL, description TEXT NOT NULL, sku TEXT,
 qty_billed INTEGER NOT NULL, qty_received INTEGER,
 unit_cost_cad REAL NOT NULL, best_before TEXT,
 match_note TEXT NOT NULL DEFAULT '',
 FOREIGN KEY(invoice_id) REFERENCES invoices(invoice_id));
CREATE TABLE IF NOT EXISTS orders (
 order_id TEXT PRIMARY KEY, supplier_id TEXT NOT NULL, created_date TEXT NOT NULL,
 delivery_date TEXT NOT NULL, status TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS order_lines (
 order_id TEXT NOT NULL, sku TEXT NOT NULL, qty_ordered INTEGER NOT NULL,
 qty_received INTEGER NOT NULL DEFAULT 0, unit_cost_cad REAL NOT NULL,
 case_pack INTEGER NOT NULL, PRIMARY KEY(order_id,sku),
 FOREIGN KEY(order_id) REFERENCES orders(order_id));
CREATE TABLE IF NOT EXISTS staged_issues (
 issue_id TEXT PRIMARY KEY, issue_type TEXT NOT NULL, source_ref TEXT,
 sku TEXT, date TEXT, description TEXT, reported_qty INTEGER,
 unit_price_cad REAL, reported_onhand INTEGER, status TEXT NOT NULL DEFAULT 'open',
 resolution TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS counts (
 count_id TEXT PRIMARY KEY, date TEXT NOT NULL, sku TEXT NOT NULL, expected_units INTEGER NOT NULL,
 counted_units INTEGER NOT NULL, adjustment_units INTEGER NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS markdowns (
 markdown_id TEXT PRIMARY KEY, date TEXT NOT NULL, sku TEXT NOT NULL,
 lot_id TEXT, old_price_cad REAL NOT NULL, new_price_cad REAL NOT NULL,
 qty_eligible INTEGER NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS price_changes (
 change_id TEXT PRIMARY KEY, date TEXT NOT NULL, sku TEXT NOT NULL,
 old_price_cad REAL NOT NULL, new_price_cad REAL NOT NULL,
 old_cost_cad REAL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def initialize(path=None):
    with connect(path) as c:
        c.executescript(SCHEMA)
        c.commit()


def installed(path=None):
    initialize(path)
    with connect(path) as c:
        return bool(c.execute('SELECT COUNT(*) FROM products').fetchone()[0])


def _required(frame: pd.DataFrame, names, label):
    missing=[col for col in names if col not in frame.columns]
    if missing: raise StoreError(f'{label}: missing columns: {", ".join(missing)}')


def _day(value, field='date'):
    try:
        s = str(value)[:10]
        return date.fromisoformat(s).isoformat()
    except (ValueError, TypeError):
        raise StoreError(f'Invalid {field}: {value!r} (use YYYY-MM-DD)')


def _int(value, field, *, signed=False):
    try:
        if pd.isna(value) or float(value) != int(float(value)):
            raise ValueError()
        n=int(float(value))
    except (ValueError,TypeError,OverflowError):
        raise StoreError(f'{field} must be a whole number; got {value!r}.')
    if not signed and n<0: raise StoreError(f'{field} cannot be negative: {n}')
    return n


def _cost(value, field, optional=False):
    if value is None or (isinstance(value,str) and not value.strip()) or pd.isna(value):
        if optional:return None
        raise StoreError(f'{field} is required.')
    try: n=float(value)
    except (TypeError,ValueError): raise StoreError(f'{field} must be numeric.')
    if not math.isfinite(n) or n<=0: raise StoreError(f'{field} must be greater than zero.')
    return round(n,4)


def _meta(c,k,v):
    c.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(k,str(v)))


def _prep_input(data: dict):
    required = ['sales_history','purchases_history','inventory_history']
    for name in required:
        if name not in data: raise StoreError(f'Missing historical file: {name}.')
    sales=data['sales_history'].copy(); receipts=data['purchases_history'].copy(); inv=data['inventory_history'].copy()
    _required(sales,['date','sku','units_sold','unit_price_cad'],'Historical sales')
    _required(receipts,['date','sku','units_received','unit_cost_cad'],'Historical receipts')
    _required(inv,['date','sku','opening_stock_units','closing_stock_units'],'Inventory snapshots')
    if 'products' not in data:
        _required(sales,['category','item_name'],'Historical sales (if no product catalog provided)')
        products=sales[['sku','item_name','category']].drop_duplicates('sku').copy()
        products['barcode']='';products['unit']='each'
        products['unit_price_cad']=sales.groupby('sku').unit_price_cad.last().reindex(products.sku).values
        products['unit_cost_cad']=products.sku.map(receipts.sort_values('date').groupby('sku').unit_cost_cad.last())
        products['price_sensitive']=0; products['tax_class']='Review GST/HST'
    else: products=data['products'].copy()
    _required(products,['sku','item_name','category','unit_price_cad'],'Product list')
    defaults={'barcode':'','unit':'each','unit_cost_cad':None,'price_sensitive':0,'tax_class':'Review GST/HST'}
    for col,val in defaults.items():
        if col not in products:products[col]=val
    if products.sku.astype(str).duplicated().any(): raise StoreError('Product list contains duplicate SKUs.')
    keys=set(products.sku.astype(str))
    for f,label in [(sales,'Sales'),(receipts,'Receipts'),(inv,'Inventory')]:
        f['sku']=f.sku.astype(str)
        if set(f.sku)-keys: raise StoreError(f'{label}: unknown SKU(s): {", ".join(sorted(set(f.sku)-keys)[:4])}')
        f['date']=f.date.map(_day)
    sales['units_sold']=sales.units_sold.map(lambda v:_int(v,'units_sold'))
    sales['unit_price_cad']=sales.unit_price_cad.map(lambda v:_cost(v,'unit_price_cad'))
    receipts['units_received']=receipts.units_received.map(lambda v:_int(v,'units_received'))
    receipts['unit_cost_cad']=receipts.unit_cost_cad.map(lambda v:_cost(v,'unit_cost_cad',optional=True))
    for col in ['opening_stock_units','closing_stock_units']:
        inv[col]=inv[col].map(lambda v:_int(v,col))
    if not len(inv) or not len(sales): raise StoreError('Historical sales and inventory cannot be empty.')
    if inv[['date','sku']].duplicated().any():raise StoreError('Inventory has duplicate date/SKU snapshots.')
    latest=inv.groupby('sku').date.max()
    if set(latest.index)!=keys or latest.nunique()!=1:
        raise StoreError('Every product needs an inventory snapshot on the same final historical day.')
    lastday=latest.iloc[0]
    if sales.date.max()>lastday or (not receipts.empty and receipts.date.max()>lastday):
        raise StoreError('Historical sales/receipts cannot occur after the final inventory snapshot.')
    # Reconcile across any gaps in snapshots (including daily snapshots).
    sold=sales.groupby(['date','sku']).units_sold.sum().to_dict()
    rec=receipts.groupby(['date','sku']).units_received.sum().to_dict()
    for sku,part in inv.sort_values('date').groupby('sku'):
        previous=None
        for row in part.itertuples():
            if previous is not None:
                from_day=date.fromisoformat(previous.date)
                to_day=date.fromisoformat(row.date)
                expected_open=previous.closing_stock_units
                elapsed=(to_day-from_day).days
                if elapsed<1:raise StoreError(f'Overlapping snapshots for {sku}.')
                # Missing intermediate days are reconciled from captured movements.
                if elapsed>1:
                    for n in range(1,elapsed):
                        stamp=(from_day+pd.Timedelta(days=n)).isoformat()
                        expected_open += rec.get((stamp,sku),0) - sold.get((stamp,sku),0)
                if expected_open!=row.opening_stock_units:
                    raise StoreError(f'Inventory opening balance does not reconcile: {sku} on {row.date}.')
            expected=int(row.opening_stock_units)+rec.get((row.date,sku),0)-sold.get((row.date,sku),0)
            if expected!=int(row.closing_stock_units):
                raise StoreError(f'Inventory closing balance does not reconcile: {sku} on {row.date}.')
            previous=row
    return products,sales,receipts,inv,lastday


def import_store(data:dict, path=None, name='Maple Corner Grocery', demo=False):
    """Atomic reset only after every input has passed reconciliation."""
    products,sales,receipts,inv,baseline=_prep_input(data)
    initialize(path)
    sup=data.get('suppliers')
    # A real store without a supplier catalog starts with an empty supplier
    # master, not invented demo suppliers. The setup wizard can add them.
    if sup is None:sup=pd.DataFrame(columns=[
        'supplier_id','supplier_name','supplier_type','order_weekdays','delivery_weekdays','order_cutoff','minimum_order_cad','lead_days'])
    mappings=data.get('supplier_items')
    if mappings is None: mappings=pd.DataFrame(columns=['supplier_id','supplier_sku','sku','case_pack','last_case_cost_cad','preferred'])
    pol=data.get('category_policies')
    if pol is None:
        defaults={row[0]:row for row in CATEGORIES}
        rows=[]
        for cat in sorted(products.category.unique()):
            p=defaults.get(cat,(cat,7,14,35,2,0.38,0))
            rows.append((*p,3,0.35 if p[-1] else 0.20))
        pol=pd.DataFrame(rows,columns=['category','low_days','target_days','high_days','lead_days',
                                        'target_margin','track_dates','silent_zero_days','max_markdown_pct'])
    lots=data.get('opening_lots',pd.DataFrame())
    issues=data.get('data_quality_examples',pd.DataFrame())
    demo_invoices=data.get('invoice_lines_example',pd.DataFrame())
    # Validate catalogs and key columns before deleting the previous store.
    for label, f, cols in [
        ('Suppliers',sup,['supplier_id','supplier_name','supplier_type','order_weekdays','delivery_weekdays','order_cutoff','minimum_order_cad','lead_days']),
        ('Supplier items',mappings,['supplier_id','supplier_sku','sku','case_pack','last_case_cost_cad','preferred']),
        ('Category policies',pol,['category','low_days','target_days','high_days','lead_days','target_margin','track_dates','silent_zero_days','max_markdown_pct'])]:
        _required(f,cols,label)
    if set(products.category) - set(pol.category):raise StoreError('Policy missing for one or more categories.')
    if len(mappings) and (set(mappings.sku)-set(products.sku)):raise StoreError('Supplier item mapping includes unknown SKUs.')
    if len(lots) and (set(lots.sku)-set(products.sku)):raise StoreError('Opening lot includes an unknown SKU.')
    if len(sup) and sup.supplier_id.duplicated().any():raise StoreError('Duplicate supplier IDs.')
    # Recheck shelf-life lots against each SKU's opening inventory baseline.
    final=inv[inv.date==baseline].set_index('sku').closing_stock_units
    if len(lots):
        lot_sum=lots.groupby('sku').starting_units.sum()
        for sku,n in lot_sum.items():
            if int(n)>int(final.loc[sku]):raise StoreError(f'Lot balance exceeds stock for {sku}.')
    with connect(path) as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            for t in ['invoice_lines','invoices','order_lines','orders','counts','markdowns',
                      'movement_lots',
                      'price_changes','staged_issues','lots','movements','baseline','inventory_history',
                      'supplier_items','suppliers','policies','products','meta']:
                c.execute(f'DELETE FROM {t}')
            for row in products.itertuples(index=False):
                c.execute('INSERT INTO products VALUES(?,?,?,?,?,?,?,?,?)',(
                    str(row.sku),str(row.item_name),str(row.category),str(row.barcode) if pd.notna(row.barcode) else '',
                    str(row.unit),_cost(row.unit_price_cad,'unit_price_cad'),
                    _cost(row.unit_cost_cad,'unit_cost_cad',optional=True),int(row.price_sensitive),str(row.tax_class)))
            c.executemany('INSERT INTO suppliers VALUES(?,?,?,?,?,?,?,?)',
                          [tuple(r) for r in sup[['supplier_id','supplier_name','supplier_type','order_weekdays','delivery_weekdays','order_cutoff','minimum_order_cad','lead_days']].itertuples(index=False,name=None)])
            c.executemany('INSERT INTO policies VALUES(?,?,?,?,?,?,?,?,?)',
                          [tuple(r) for r in pol[['category','low_days','target_days','high_days','lead_days','target_margin','track_dates','silent_zero_days','max_markdown_pct']].itertuples(index=False,name=None)])
            for r in mappings.itertuples(index=False):
                c.execute('INSERT INTO supplier_items VALUES(?,?,?,?,?,?)',(
                    str(r.supplier_id),str(r.supplier_sku),str(r.sku),_int(r.case_pack,'case_pack'),
                    _cost(r.last_case_cost_cad,'case cost',optional=True),int(r.preferred)))
            c.executemany('INSERT INTO inventory_history VALUES(?,?,?,?)',[
                tuple(r) for r in inv[['date','sku','opening_stock_units','closing_stock_units']].itertuples(index=False,name=None)])
            c.executemany('INSERT INTO baseline VALUES(?,?,?)',[
                (str(sku),baseline,int(count)) for sku,count in final.items()])
            # Historical transactions are for demand/cost reporting only.  Stock uses
            # the verified last-day baseline plus subsequent movements.
            for i,r in enumerate(sales.itertuples(index=False)):
                transaction=getattr(r,'transaction_id',None)
                mid=f'hist-sale:{transaction if pd.notna(transaction) else i}'
                c.execute('INSERT INTO movements VALUES(?,?,?,?,?,?,?,?,?,?)',(
                    mid,str(r.date),str(r.sku),'sale',int(r.units_sold),float(r.unit_price_cad),None,
                    'historical-pos','',None))
            for i,r in enumerate(receipts.itertuples(index=False)):
                transaction=getattr(r,'receipt_id',None)
                mid=f'hist-receipt:{transaction if pd.notna(transaction) else i}'
                supplier=getattr(r,'supplier_id',None)
                c.execute('INSERT INTO movements VALUES(?,?,?,?,?,?,?,?,?,?)',(
                    mid,str(r.date),str(r.sku),'receipt',int(r.units_received),None,
                    _cost(r.unit_cost_cad,'historical receipt cost',optional=True),
                    'historical-receipt','',str(supplier) if supplier is not None and pd.notna(supplier) else None))
            for r in lots.itertuples(index=False):
                c.execute('INSERT INTO lots VALUES(?,?,?,?,?,?)',(
                    str(r.lot_id),str(r.sku),_day(r.received_date),_day(r.best_before,'best_before'),
                    _int(r.starting_units,'lot units'),str(r.source_ref)))
            for r in issues.itertuples(index=False):
                c.execute('INSERT INTO staged_issues VALUES(?,?,?,?,?,?,?,?,?,?,?)',(
                    str(r.issue_id),str(r.issue_type),str(r.source_ref),str(r.sku) if pd.notna(r.sku) else '',
                    _day(r.date),str(r.description),
                    _int(r.reported_qty,'reported qty') if pd.notna(r.reported_qty) and str(r.reported_qty).strip() else None,
                    _cost(r.unit_price_cad,'sale unit price',optional=True),
                    _int(r.reported_onhand,'reported count',signed=True) if pd.notna(r.reported_onhand) and str(r.reported_onhand).strip() else None,
                    str(r.status),'',))
            _meta(c,'baseline_date',baseline)
            _meta(c,'store_name',name)
            _meta(c,'demo','1' if demo else '0')
            _meta(c,'last_completed_sales_day',baseline)
            if len(demo_invoices):_store_invoices(c,demo_invoices,source='Bundled demonstration invoice')
            c.commit()
        except Exception:
            c.rollback()
            raise
    return {'skus':len(products),'categories':products.category.nunique(),
            'sales_lines':len(sales),'receipt_lines':len(receipts),'last_day':baseline}


def seed_demo(path=None,today=None):
    day=today or date.today()
    return import_store(dataset(day),path,'Maple Corner Grocery (Demo)',demo=True)


def load(path=None)->dict:
    initialize(path)
    with connect(path) as c:
        tables=['products','suppliers','supplier_items','policies','baseline','inventory_history','movements','movement_lots',
                'lots','invoices','invoice_lines','orders','order_lines','staged_issues','counts',
                'markdowns','price_changes']
        frames={table:pd.read_sql_query(f'SELECT * FROM {table}',c) for table in tables}
        frames['meta']=dict(c.execute('SELECT key,value FROM meta').fetchall())
    return frames


def _delta(kind,units):
    return units if kind in ('receipt','adjustment') else -units


def _validate_balances(c):
    baseline=dict(c.execute('SELECT sku,closing_units FROM baseline').fetchall())
    cutoff=c.execute("SELECT value FROM meta WHERE key='baseline_date'").fetchone()[0]
    events=c.execute('''SELECT date,sku,SUM(CASE kind WHEN 'receipt' THEN units WHEN 'adjustment' THEN units
       ELSE -units END) FROM movements WHERE date>? GROUP BY date,sku ORDER BY date,sku''',(cutoff,)).fetchall()
    for d,sku,delta in events:
        baseline[sku]+=int(delta)
        if baseline[sku]<0:raise StoreError(f'{sku} would have negative stock on {d} ({baseline[sku]} units). No changes saved.')
    return baseline


def balances(path=None):
    with connect(path) as c:
        return _validate_balances(c)


def import_daily(sales=None,receipts=None,path=None):
    if sales is None and receipts is None:raise StoreError('Choose at least one daily CSV.')
    data=load(path)
    if not data['meta']: raise StoreError('First onboard the store.')
    cutoff=data['meta']['baseline_date']
    p=data['products'].set_index('sku')
    prepared=[]; days=[]; staged_sales=[]
    for frame,kind,label,qcol,pricecol in [
        (sales,'sale','Daily sales','units_sold','unit_price_cad'),
        (receipts,'receipt','Daily received purchases','units_received','unit_cost_cad')]:
        if frame is None: continue
        _required(frame,['date','sku',qcol],label)
        clean=frame.copy()
        clean['sku']=clean.sku.astype(str).str.strip()
        clean['date']=clean.date.map(_day)
        if any(x<=cutoff for x in clean.date):raise StoreError(f'{label}: use dates later than stock baseline {cutoff}.')
        unknown=set(clean.sku)-set(p.index)
        clean[qcol]=clean[qcol].map(lambda v:_int(v,qcol))
        if unknown:
            if kind!='sale':
                raise StoreError(f'{label}: unknown supplier receipt SKUs {", ".join(sorted(unknown)[:3])}. Add product mapping first.')
            unknown_rows=clean[clean.sku.isin(unknown)].copy()
            if pricecol not in unknown_rows:
                raise StoreError('Unidentified daily sales must include unit_price_cad to measure their impact.')
            unknown_rows[pricecol]=unknown_rows[pricecol].map(lambda v:_cost(v,'unidentified sale unit price'))
            for (d,ext),group in unknown_rows.groupby(['date','sku']):
                qty=int(group[qcol].sum())
                if not qty:continue
                price=float((group[qcol]*group[pricecol]).sum()/qty)
                staged_sales.append((f'DQ-UPLOAD-{d}-{ext}','unidentified_sale',ext,'',d,
                   f'Unknown daily POS item {ext}',qty,price,None,'open',''))
            clean=clean[~clean.sku.isin(unknown)]
        if pricecol not in clean:clean[pricecol]=None
        costs=[]
        for r in clean.itertuples(index=False):
            val=getattr(r,pricecol)
            if pd.isna(val) or str(val).strip()=='':val=p.loc[r.sku,'unit_price_cad' if kind=='sale' else 'unit_cost_cad']
            costs.append(_cost(val,pricecol,optional=(kind=='receipt')))
        clean[pricecol]=costs
        days+=list(clean.date)
        for (d,sku),group in clean.groupby(['date','sku'],sort=True):
            qty=int(group[qcol].sum())
            weights=group[qcol].to_numpy(dtype=float)
            vals=group[pricecol].to_numpy(dtype=float)
            price=round(float((weights*vals).sum()/weights.sum()),4) if weights.sum()>0 and all(math.isfinite(x) for x in vals) else None
            if kind=='sale' and price is None:price=float(p.loc[sku,'unit_price_cad'])
            prepared.append((f'daily-{kind}:{d}:{sku}',d,sku,kind,qty,
                             price if kind=='sale' else None,price if kind=='receipt' else None,
                             'daily-csv','',None))
    with connect(path) as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            for issue in staged_sales:
                c.execute("INSERT INTO staged_issues VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(issue_id) DO UPDATE SET reported_qty=excluded.reported_qty, "
                    "unit_price_cad=excluded.unit_price_cad WHERE staged_issues.status='open' ",issue)
            for entry in prepared:
                _,d,sku,kind,qty,price,cost,*_=entry
                if kind=='receipt':
                    existing=c.execute('''SELECT COUNT(*) FROM movements WHERE date=? AND sku=? AND source='invoice' ''',(d,sku)).fetchone()[0]
                    if existing:raise StoreError(f'{sku} on {d}: this receipt is already recorded from an invoice. Remove the duplicate CSV row.')
                c.execute('''INSERT INTO movements VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(movement_id) DO UPDATE SET units=excluded.units,
                    unit_price_cad=excluded.unit_price_cad,unit_cost_cad=excluded.unit_cost_cad''',entry)
                if kind=='receipt' and cost is not None:
                    c.execute('UPDATE products SET unit_cost_cad=? WHERE sku=?',(cost,sku))
            _validate_balances(c)
            if sales is not None and len(sales):
                # Treat a day as complete only when the file enumerates all store
                # SKUs, including zero-sales lines. Partial uploads do not create
                # spurious silent-stockout alerts across the rest of the catalog.
                count_skus=int(c.execute('SELECT COUNT(*) FROM products').fetchone()[0])
                complete_dates=[]
                for d, part in sales.groupby('date'):
                    if len(set(part.sku.astype(str)))>=count_skus:
                        complete_dates.append(_day(d))
                if complete_dates:
                    current=c.execute("SELECT value FROM meta WHERE key='last_completed_sales_day'").fetchone()[0]
                    _meta(c,'last_completed_sales_day',max(current,max(complete_dates)))
            c.commit()
        except Exception:
            c.rollback();raise
    return {'rows_imported':len(prepared),'quarantined_sales':len(staged_sales),
            'through':max(days) if days else cutoff}


def _store_invoices(c, df, source='Uploaded invoice'):
    _required(df,['invoice_no','invoice_date','supplier_id','line_no','supplier_sku',
                  'description','qty_billed','unit_cost_cad'],'Invoice file')
    supplierids={r[0] for r in c.execute('SELECT supplier_id FROM suppliers')}
    known={r[0] for r in c.execute('SELECT sku FROM products')}
    count=0
    for (sid,invno),part in df.groupby(['supplier_id','invoice_no'],sort=False):
        sid=str(sid);invno=str(invno).strip()
        if sid not in supplierids:raise StoreError(f'Unknown supplier {sid}. Add the supplier first.')
        invoice_date=_day(part.iloc[0]['invoice_date'])
        if any(part.invoice_date.astype(str).str[:10]!=invoice_date):raise StoreError('Invoice lines have inconsistent dates.')
        if c.execute('SELECT 1 FROM invoices WHERE supplier_id=? AND invoice_no=?',(sid,invno)).fetchone():
            raise StoreError(f'Invoice {invno} from {sid} was already imported; no duplicate created.')
        iid=f'INV-{uuid.uuid4().hex[:12].upper()}'
        c.execute('INSERT INTO invoices(invoice_id,supplier_id,invoice_no,invoice_date,source_name,status) VALUES(?,?,?,?,?,?)',
                  (iid,sid,invno,invoice_date,source,'Pending'))
        for r in part.itertuples(index=False):
            vendor_sku=str(r.supplier_sku).strip()
            mapped=c.execute('SELECT sku FROM supplier_items WHERE supplier_id=? AND supplier_sku=?',(sid,vendor_sku)).fetchone()
            sku=str(getattr(r,'sku','')).strip()
            sku= sku if sku in known else (mapped[0] if mapped else None)
            if not sku and vendor_sku in known:sku=vendor_sku
            datefield=getattr(r,'best_before',None)
            expiry=_day(datefield,'best_before') if datefield is not None and pd.notna(datefield) and str(datefield).strip() else None
            qbill=_int(r.qty_billed,'billed units')
            qrecv=getattr(r,'qty_received',None)
            qrecv=_int(qrecv,'received units') if qrecv is not None and pd.notna(qrecv) else None
            c.execute('''INSERT INTO invoice_lines(line_id,invoice_id,line_no,supplier_sku,description,sku,
                       qty_billed,qty_received,unit_cost_cad,best_before,match_note)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)''',(
                    f'LINE-{uuid.uuid4().hex[:14].upper()}',iid,_int(r.line_no,'line_no'),vendor_sku,
                    str(r.description),sku,qbill,qrecv,_cost(r.unit_cost_cad,'invoice unit cost'),expiry,
                    'Saved supplier mapping' if mapped else 'Confirm mapping'))
            count+=1
    return count


def import_invoice(df:pd.DataFrame,path=None,source='Upload'):
    with connect(path) as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            n=_store_invoices(c,df,source)
            c.commit()
            return n
        except Exception:
            c.rollback();raise


def post_invoice(invoice_id:str, edited:pd.DataFrame,order_id=None,path=None):
    """Post only owner-confirmed received quantities; billed quantities are audit-only."""
    _required(edited,['line_id','sku','qty_received','unit_cost_cad','best_before'],'Verified invoice')
    with connect(path) as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            invoice=c.execute('SELECT * FROM invoices WHERE invoice_id=?',(invoice_id,)).fetchone()
            if not invoice:raise StoreError('Invoice not found.')
            if invoice['status']!='Pending':raise StoreError('Invoice already posted or cancelled.')
            cutoff=c.execute("SELECT value FROM meta WHERE key='baseline_date'").fetchone()[0]
            if invoice['invoice_date']<=cutoff:raise StoreError(f'Invoice date must be after inventory baseline {cutoff}.')
            if order_id:
                o=c.execute('SELECT * FROM orders WHERE order_id=?',(order_id,)).fetchone()
                if not o or o['supplier_id']!=invoice['supplier_id'] or o['status'] not in ('Placed','Partially received'):
                    raise StoreError('Choose a placed order from this supplier or leave order blank.')
            expected={r['line_id']:r for r in c.execute('SELECT * FROM invoice_lines WHERE invoice_id=?',(invoice_id,))}
            if set(str(x) for x in edited.line_id)!=set(expected):raise StoreError('Each invoice line must be verified once.')
            known={r[0]:(r[1],r[2]) for r in c.execute('''SELECT p.sku,p.category,co.track_dates FROM products p JOIN policies co ON p.category=co.category''')}
            invoiced=[]
            for r in edited.itertuples(index=False):
                original=expected[str(r.line_id)]
                sku=str(r.sku).strip()
                if sku not in known:raise StoreError(f'Unmatched invoice item: {original["description"]}. Fix its SKU first.')
                qty=_int(r.qty_received,'received quantity')
                cost=_cost(r.unit_cost_cad,'invoice cost')
                datefield=getattr(r,'best_before',None)
                expiry=_day(datefield,'best_before') if datefield is not None and pd.notna(datefield) and str(datefield).strip() else None
                if qty and known[sku][1] and not expiry:
                    raise StoreError(f'{sku}: enter a best-before date for short-life stock.')
                if expiry and expiry < invoice['invoice_date']:
                    raise StoreError(f'{sku}: best-before date predates receipt; hold for review.')
                if qty:
                    duplicate=c.execute('''SELECT 1 FROM movements WHERE date=? AND sku=? AND source='daily-csv' AND kind='receipt' ''',
                                        (invoice['invoice_date'],sku)).fetchone()
                    if duplicate:raise StoreError(f'{sku}: daily receipt CSV already recorded stock on {invoice["invoice_date"]}. Resolve duplicate before posting invoice.')
                invoiced.append((original,sku,qty,cost,expiry))
            received_by_sku={}
            for original,sku,qty,cost,expiry in invoiced:
                c.execute('''UPDATE invoice_lines SET sku=?,qty_received=?,unit_cost_cad=?,best_before=?,match_note='Owner verified'
                          WHERE line_id=?''',(sku,qty,cost,expiry,original['line_id']))
                if not qty:continue
                mid=f'invoice:{original["line_id"]}'
                c.execute('INSERT INTO movements VALUES(?,?,?,?,?,?,?,?,?,?)',(
                    mid,invoice['invoice_date'],sku,'receipt',qty,None,cost,'invoice',
                    f'Invoice {invoice["invoice_no"]}, billed {original["qty_billed"]}',invoice['supplier_id']))
                c.execute('UPDATE products SET unit_cost_cad=? WHERE sku=?',(cost,sku))
                received_by_sku[sku]=received_by_sku.get(sku,0)+qty
                if expiry:
                    c.execute('INSERT INTO lots VALUES(?,?,?,?,?,?)',(
                        f'LOT-{original["line_id"]}',sku,invoice['invoice_date'],expiry,qty,
                        invoice['invoice_no']))
                supplier_sku=original['supplier_sku']
                mapping=c.execute('''SELECT sku FROM supplier_items WHERE supplier_id=? AND supplier_sku=?''',
                                  (invoice['supplier_id'],supplier_sku)).fetchone()
                if mapping and mapping['sku']!=sku:
                    raise StoreError(f'Supplier code {supplier_sku} already maps to a different SKU; fix it in the product catalog.')
                if not mapping:
                    existing=c.execute('''SELECT case_pack FROM supplier_items WHERE sku=? ORDER BY preferred DESC LIMIT 1''',(sku,)).fetchone()
                    case_pack=int(existing[0]) if existing else 1
                    c.execute('INSERT INTO supplier_items VALUES(?,?,?,?,?,?)',(
                        invoice['supplier_id'],supplier_sku,sku,case_pack,round(cost*case_pack,2),0))
                else:
                    c.execute('UPDATE supplier_items SET last_case_cost_cad=? WHERE supplier_id=? AND supplier_sku=?',(
                        round(cost*int(c.execute('SELECT case_pack FROM supplier_items WHERE supplier_id=? AND supplier_sku=?',(invoice['supplier_id'],supplier_sku)).fetchone()[0]),2),
                        invoice['supplier_id'],supplier_sku))
            if order_id:
                for sku,units in received_by_sku.items():
                    line=c.execute('SELECT * FROM order_lines WHERE order_id=? AND sku=?',(order_id,sku)).fetchone()
                    if line:
                        c.execute('UPDATE order_lines SET qty_received=qty_received+? WHERE order_id=? AND sku=?',
                                  (units,order_id,sku))
                incomplete=c.execute('SELECT COUNT(*) FROM order_lines WHERE order_id=? AND qty_received < qty_ordered',(order_id,)).fetchone()[0]
                c.execute('UPDATE orders SET status=? WHERE order_id=?',('Partially received' if incomplete else 'Received',order_id))
            c.execute("UPDATE invoices SET status='Posted',order_id=? WHERE invoice_id=?",(order_id,invoice_id))
            _validate_balances(c)
            c.commit()
        except Exception:
            c.rollback();raise
    return len(invoiced)


def set_policy(category:str,values:dict,path=None):
    low=_int(values['low_days'],'low days')
    target=_int(values['target_days'],'target days')
    high=_int(values['high_days'],'high days')
    lead=_int(values['lead_days'],'lead days')
    if not 0<low<target<high or lead>21 or high>180:raise StoreError('Set low < target < high, and lead time from 0 to 21 days.')
    margin=float(values['target_margin'])
    if not 0.05<=margin<=0.80:raise StoreError('Target margin must be 5% to 80%.')
    with connect(path) as c,c:
        c.execute('''UPDATE policies SET low_days=?,target_days=?,high_days=?,lead_days=?,
                   target_margin=?,track_dates=?,silent_zero_days=?,max_markdown_pct=? WHERE category=?''',(
            low,target,high,lead,margin,int(values['track_dates']),_int(values['silent_zero_days'],'zero-sales days'),
            float(values['max_markdown_pct']),category))


def set_supplier(supplier_id:str,changes:dict,path=None):
    for field in ('order_weekdays','delivery_weekdays'):
        digits=[int(v) for v in str(changes[field]).split(',') if v.strip()]
        if not digits or any(x<0 or x>6 for x in digits):raise StoreError(f'{field}: use comma-separated weekdays 0 (Mon) through 6 (Sun).')
    cutoff=str(changes['order_cutoff'])
    if len(cutoff)!=5 or cutoff[2]!=':' or not 0<=int(cutoff[:2])<=23 or not 0<=int(cutoff[3:])<=59:
        raise StoreError('Cutoff must be HH:MM (24-hour time).')
    lead=_int(changes['lead_days'],'lead days')
    if lead>21:raise StoreError('Lead time must be 0 to 21 days.')
    minimum=float(changes['minimum_order_cad'])
    if not math.isfinite(minimum) or minimum<0:raise StoreError('Minimum order must be nonnegative.')
    with connect(path) as c,c:
        c.execute('''UPDATE suppliers SET order_weekdays=?,delivery_weekdays=?,order_cutoff=?,
                    minimum_order_cad=?,lead_days=? WHERE supplier_id=?''',(
                    changes['order_weekdays'],changes['delivery_weekdays'],cutoff,minimum,lead,supplier_id))


def _new_id(prefix):return f'{prefix}-{uuid.uuid4().hex[:10].upper()}'


def record_count(sku:str,actual:int,day:str,note='',path=None,issue_id=None):
    actual=_int(actual,'Counted units')
    day=_day(day)
    with connect(path) as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            known=c.execute('SELECT 1 FROM products WHERE sku=?',(sku,)).fetchone()
            if not known:raise StoreError('Unknown SKU.')
            projected=_validate_balances(c)[sku]
            delta=actual-projected
            count_id=_new_id('COUNT')
            c.execute('INSERT INTO counts VALUES(?,?,?,?,?,?,?)',(count_id,day,sku,projected,actual,delta,note))
            if delta:
                c.execute('INSERT INTO movements VALUES(?,?,?,?,?,?,?,?,?,?)',(
                    f'count:{count_id}',day,sku,'adjustment',delta,None,None,'physical-count',note,None))
            if issue_id:
                c.execute("UPDATE staged_issues SET status='resolved',resolution=? WHERE issue_id=?",(
                    f'Counted {actual} units; adjustment {delta:+d}',issue_id))
            _validate_balances(c)
            c.commit()
        except Exception:
            c.rollback();raise
    return {'previous':projected,'counted':actual,'adjustment':delta}


def update_cost(sku:str,cost:float,path=None):
    cost=_cost(cost,'unit cost')
    with connect(path) as c,c:
        if not c.execute('SELECT 1 FROM products WHERE sku=?',(sku,)).fetchone():raise StoreError('Unknown product.')
        c.execute('UPDATE products SET unit_cost_cad=? WHERE sku=?',(cost,sku))


def update_barcode(sku:str,barcode:str,path=None):
    barcode=str(barcode).strip()
    if len(barcode)<6:raise StoreError('Enter a barcode with at least 6 characters.')
    with connect(path) as c,c:
        if c.execute('SELECT 1 FROM products WHERE barcode=? AND sku<>?',(barcode,sku)).fetchone():
            raise StoreError('This barcode is assigned to another item. Choose the correct value.')
        c.execute('UPDATE products SET barcode=? WHERE sku=?',(barcode,sku))


def resolve_staged(issue_id:str, sku=None,action='map',verified_count=None,path=None):
    with connect(path) as c:
        r=c.execute('SELECT * FROM staged_issues WHERE issue_id=? AND status="open"',(issue_id,)).fetchone()
        if not r:raise StoreError('Issue no longer open.')
        row=dict(r)
    if action=='count':
        if verified_count is None:raise StoreError('Enter the verified nonnegative count.')
        return record_count(row['sku'],verified_count,date.today().isoformat(),f'Corrected raw entry {issue_id}',path,issue_id)
    with connect(path) as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            if action=='map' and row['issue_type']=='unidentified_sale':
                if sku not in {x[0] for x in c.execute('SELECT sku FROM products')}:
                    raise StoreError('Select an existing product to match the unidentified sale.')
                # Unknown POS line was staged after baseline and was not counted before.
                c.execute('INSERT INTO movements VALUES(?,?,?,?,?,?,?,?,?,?)',(
                    f'staged-sale:{issue_id}',row['date'],sku,'sale',int(row['reported_qty']),
                    float(row['unit_price_cad']),None,'resolved-pos',f'Matched {row["source_ref"]}',None))
                resolution=f'Matched POS code {row["source_ref"]} to {sku}; posted sale.'
            elif action=='exclude':
                resolution='Excluded from calculations after manual review; no stock movement posted.'
            else:
                raise StoreError('Use an available resolution for this issue.')
            c.execute("UPDATE staged_issues SET status='resolved',resolution=? WHERE issue_id=?",(resolution,issue_id))
            _validate_balances(c)
            c.commit()
            return resolution
        except Exception:
            c.rollback();raise


def create_order(supplier_id:str,items:list[dict],deliver:str,day:str,path=None):
    if not items:raise StoreError('No recommended items for this supplier.')
    oid=_new_id('PO');day=_day(day); deliver=_day(deliver,'delivery date')
    with connect(path) as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            if c.execute("SELECT 1 FROM orders WHERE supplier_id=? AND status='Draft'",(supplier_id,)).fetchone():
                raise StoreError('A draft already exists for this supplier. Review it instead of creating a duplicate.')
            if supplier_id not in {r[0] for r in c.execute('SELECT supplier_id FROM suppliers')}:
                raise StoreError('Unknown supplier.')
            c.execute('INSERT INTO orders VALUES(?,?,?,?,?,?)',(oid,supplier_id,day,deliver,'Draft','Owner approval required'))
            for line in items:
                sku=str(line['sku']); qty=_int(line['order_units'],'order units')
                if not qty:continue
                pack=_int(line['case_pack'],'case pack');cost=_cost(line['unit_cost_cad'],'unit cost')
                if qty%pack:raise StoreError(f'{sku}: order quantities must be whole case packs ({pack}).')
                c.execute('INSERT INTO order_lines VALUES(?,?,?,?,?,?)',(oid,sku,qty,0,cost,pack))
            c.commit()
        except Exception:
            c.rollback();raise
    return oid


def change_order_status(order_id:str,status:str,path=None):
    if status not in ('Placed','Cancelled'):raise StoreError('Choose Place or Cancel.')
    with connect(path) as c,c:
        current=c.execute('SELECT status,supplier_id FROM orders WHERE order_id=?',(order_id,)).fetchone()
        if not current or current[0]!='Draft':raise StoreError('Only an unapproved draft can be placed or cancelled.')
        if status=='Placed':
            subtotal=c.execute('SELECT SUM(qty_ordered*unit_cost_cad) FROM order_lines WHERE order_id=?',(order_id,)).fetchone()[0] or 0
            supplier_min=c.execute('SELECT minimum_order_cad FROM suppliers WHERE supplier_id=?',(current[1],)).fetchone()[0]
            if subtotal+1e-6 < supplier_min:
                raise StoreError(f'Supplier minimum not met: order CA${subtotal:,.2f}, minimum CA${supplier_min:,.2f}. Keep this as a draft or change case quantities.')
        c.execute('UPDATE orders SET status=? WHERE order_id=?',(status,order_id))


def set_price(sku:str,new_price:float,day:str,note='',path=None):
    new_price=_cost(new_price,'new selling price')
    with connect(path) as c,c:
        row=c.execute('SELECT unit_price_cad,unit_cost_cad FROM products WHERE sku=?',(sku,)).fetchone()
        if not row:raise StoreError('Unknown product.')
        if row[1] is not None and new_price < float(row[1]):
            raise StoreError('Regular retail price cannot be below verified unit cost. Review the margin guardrail or use a separately approved markdown.')
        c.execute('INSERT INTO price_changes VALUES(?,?,?,?,?,?,?)',(
            _new_id('PRICE'),_day(day),sku,row[0],new_price,row[1],note))
        c.execute('UPDATE products SET unit_price_cad=? WHERE sku=?',(new_price,sku))
    return new_price


def prepare_markdown(sku:str,lot_id:str,discount:float,qty:int,day:str,path=None):
    if not 0<discount<1:raise StoreError('Discount must be between 0 and 100%.')
    qty=_int(qty,'markdown units')
    with connect(path) as c,c:
        row=c.execute('SELECT unit_price_cad FROM products WHERE sku=?',(sku,)).fetchone()
        if not row:raise StoreError('Unknown product.')
        if lot_id and not c.execute('SELECT 1 FROM lots WHERE lot_id=? AND sku=?',(lot_id,sku)).fetchone():
            raise StoreError('Lot not found.')
        allowed=c.execute('''SELECT co.max_markdown_pct FROM products p JOIN policies co
                             ON p.category=co.category WHERE p.sku=?''',(sku,)).fetchone()
        if not allowed or discount>float(allowed[0])+1e-9:
            raise StoreError('Discount exceeds this category maximum. Update the policy before preparing labels.')
        mid=_new_id('MARK')
        c.execute('INSERT INTO markdowns VALUES(?,?,?,?,?,?,?,?,?)',(
            mid,_day(day),sku,lot_id or None,row[0],round(row[0]*(1-discount),2),qty,
            'Label prepared','Update your POS selling price before applying labels.'))
    return mid


def dispose_stock(sku:str,qty:int,kind:str,day:str,recovered_price:float=0,path=None,lot_id=None):
    if kind not in ('waste','donation','surplus_sale'):raise StoreError('Choose waste, donation or surplus sale.')
    qty=_int(qty,'quantity');day=_day(day)
    if qty<1:raise StoreError('Enter at least one unit.')
    if kind=='surplus_sale':recovered_price=_cost(recovered_price,'recovered selling price')
    with connect(path) as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            if lot_id:
                lot=c.execute('SELECT * FROM lots WHERE lot_id=? AND sku=?',(lot_id,sku)).fetchone()
                if not lot:raise StoreError('That lot does not belong to this product.')
                if lot['received_date']>day:raise StoreError('Cannot remove stock before the lot was received.')
            mid=_new_id('DISP')
            c.execute('INSERT INTO movements VALUES(?,?,?,?,?,?,?,?,?,?)',(
                mid,day,sku,kind,qty,recovered_price if kind=='surplus_sale' else None,
                None,'verified-disposition','Owner-confirmed units'+(f' from lot {lot_id}' if lot_id else ''),None))
            if lot_id:
                # The confirmed lot is recorded explicitly; FEFO estimation does not
                # consume the same units a second time.
                c.execute('INSERT INTO movement_lots VALUES(?,?,?)',(mid,lot_id,qty))
            _validate_balances(c)
            c.commit()
        except Exception:
            c.rollback();raise


def set_supplier_item(sku: str, supplier_id: str, supplier_sku: str, case_pack: int, path=None):
    """Owner-approved supplier assignment. No stock movement is posted."""
    case_pack = _int(case_pack,'case pack')
    if case_pack<1:raise StoreError('Case pack must be at least 1 unit.')
    supplier_sku = str(supplier_sku).strip()
    if not supplier_sku:raise StoreError('Enter the supplier item code from an invoice or catalog.')
    with connect(path) as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            product=c.execute('SELECT unit_cost_cad FROM products WHERE sku=?',(sku,)).fetchone()
            if not product:raise StoreError('Unknown product.')
            if not c.execute('SELECT 1 FROM suppliers WHERE supplier_id=?',(supplier_id,)).fetchone():
                raise StoreError('Unknown supplier.')
            mapped=c.execute('SELECT sku FROM supplier_items WHERE supplier_id=? AND supplier_sku=?',
                             (supplier_id,supplier_sku)).fetchone()
            if mapped and mapped[0]!=sku:raise StoreError(f'Code {supplier_sku} is already assigned to {mapped[0]}.')
            c.execute('UPDATE supplier_items SET preferred=0 WHERE sku=?',(sku,))
            c.execute('INSERT INTO supplier_items VALUES(?,?,?,?,?,1) '
                      'ON CONFLICT(supplier_id,supplier_sku) DO UPDATE SET case_pack=excluded.case_pack, preferred=1',
                      (supplier_id,supplier_sku,sku,case_pack,
                       round(product[0]*case_pack,2) if product[0] is not None else None))
            c.commit()
        except Exception:
            c.rollback();raise


def add_supplier(supplier_id, name, supplier_type, order_days, delivery_days, cutoff, minimum, lead, path=None):
    supplier_id=str(supplier_id).strip()
    name=str(name).strip()
    if not supplier_id or not name:raise StoreError('Supplier ID and name cannot be empty.')
    if supplier_type not in ('Wholesale','DSD','Cash & Carry'):
        raise StoreError('Select Wholesale, DSD or Cash & Carry.')
    changes={'order_weekdays':order_days,'delivery_weekdays':delivery_days,
        'order_cutoff':cutoff,'minimum_order_cad':minimum,'lead_days':lead}
    # Validate the same rules as edits.
    for field in ('order_weekdays','delivery_weekdays'):
        try:days=[int(x) for x in str(changes[field]).split(',') if x.strip()]
        except ValueError:raise StoreError(f'{field}: weekdays must be integers 0-6.')
        if not days or any(x<0 or x>6 for x in days):
            raise StoreError(f'{field}: list weekdays 0-6.')
    try:
        hh,mm=map(int,str(cutoff).split(':'))
        if not 0<=hh<24 or not 0<=mm<60:raise ValueError()
    except ValueError:raise StoreError('Cutoff must use 24-hour HH:MM format.')
    minimum=float(minimum)
    lead=_int(lead,'lead days')
    if minimum<0 or lead>21:raise StoreError('Minimum and lead must be in valid ranges.')
    with connect(path) as c,c:
        if c.execute('SELECT 1 FROM suppliers WHERE supplier_id=?',(supplier_id,)).fetchone():
            raise StoreError('Supplier ID is already in use.')
        c.execute('INSERT INTO suppliers VALUES(?,?,?,?,?,?,?,?)',(
            supplier_id,name,supplier_type,order_days,delivery_days,cutoff,minimum,lead))
