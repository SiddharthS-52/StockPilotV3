"""Local PDF output and cautious invoice reading (no AI or remote services)."""
from __future__ import annotations

import io
import re
from pathlib import Path
from PIL import Image, ImageOps
import pandas as pd
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.colors import HexColor
from reportlab.pdfbase.pdfmetrics import stringWidth


def _pdf_canvas():
    buffer=io.BytesIO()
    return buffer,Canvas(buffer,pagesize=letter)


def invoice_demo_pdf(lines:pd.DataFrame,supplier_name:str='Northern Dairy Supply')->bytes:
    if lines.empty:raise ValueError('Invoice must have lines.')
    f,c=_pdf_canvas()
    first=lines.iloc[0]
    c.setTitle('Sample Supplier Invoice - StockPilot')
    c.setFont('Helvetica-Bold',18)
    c.drawString(45,735,'SAMPLE WHOLESALE INVOICE')
    c.setFont('Helvetica',10)
    c.drawString(45,708,f'Supplier: {supplier_name}   ({first.supplier_id})')
    c.drawString(45,691,f'Invoice: {first.invoice_no}       Date: {first.invoice_date}')
    c.setFont('Helvetica-Bold',9)
    c.drawString(45,659,'Supplier item code / Description / Billed units / Unit cost')
    c.setFont('Courier',9)
    y=638
    for r in lines.itertuples(index=False):
        # This template intentionally supports reliable selectable-text extraction.
        desc=str(r.description).replace('|',' ')
        row=f'LINE | {r.supplier_sku} | {desc} | {int(r.qty_billed)} | {float(r.unit_cost_cad):.2f}'
        c.drawString(45,y,row[:105])
        y-=22
    c.setFont('Helvetica',10)
    c.drawString(45,y-32,'Billed quantity may differ from physically delivered quantity.')
    c.drawString(45,y-48,'Always verify received amounts before posting to inventory.')
    c.setFillColor(HexColor('#64748b'))
    c.drawString(45,85,'StockPilot synthetic demonstration invoice - not a real purchase.')
    c.save();return f.getvalue()


def make_label_pdf(rows:list[dict], store_name:str='Store') -> bytes:
    """Printable, explicit POS-confirmation label sheet, two columns."""
    f,c=_pdf_canvas()
    c.setTitle('StockPilot Reduced Price Labels')
    c.setFont('Helvetica-Bold',15);c.drawString(35,750,'STOCKPILOT - REDUCED PRICE LABELS')
    c.setFont('Helvetica',9);c.drawString(35,733,store_name)
    c.setFillColor(HexColor('#9a3412'))
    c.drawString(35,714,'IMPORTANT: Confirm matching price in your POS before applying labels.')
    c.setFillColor(HexColor('#0f172a'))
    per_page=12
    for n,row in enumerate(rows):
        if n>0 and n%per_page==0:
            c.showPage()
        i=n%per_page
        x=35+(i%2)*279
        y=677-(i//2)*100
        c.setStrokeColor(HexColor('#d1d5db'));c.roundRect(x,y-83,265,91,7,stroke=1,fill=0)
        c.setFillColor(HexColor('#0e463e'));c.setFont('Helvetica-Bold',10)
        c.drawString(x+12,y-9,str(row['item_name'])[:35])
        c.setFont('Helvetica',8)
        c.drawString(x+12,y-24,str(row['sku']))
        c.setFont('Helvetica-Bold',20)
        c.drawString(x+12,y-53,f"CA${float(row['new_price_cad']):.2f}")
        c.setFont('Helvetica',8)
        c.drawString(x+142,y-48,f"Was CA${float(row['old_price_cad']):.2f}")
        c.drawString(x+142,y-60,f"Lot: {str(row.get('lot_id',''))[:14]}")
        c.drawString(x+12,y-71,'POS PRICE MUST MATCH')
    c.save();return f.getvalue()


def purchase_order_pdf(order:dict,lines:pd.DataFrame,supplier_name:str,store_name='Maple Corner Grocery'):
    f,c=_pdf_canvas()
    c.setTitle(f"StockPilot {order['order_id']}")
    c.setFillColor(HexColor('#17463e'))
    c.setFont('Helvetica-Bold',20);c.drawString(42,740,'PURCHASE ORDER')
    c.setFillColor(HexColor('#0f172a'));c.setFont('Helvetica',10)
    c.drawString(42,711,store_name)
    c.drawString(42,690,f"To: {supplier_name}")
    c.drawString(42,671,f"PO: {order['order_id']}    Status: {order['status']}")
    c.drawString(42,653,f"Prepared: {order['created_date']}    Delivery: {order['delivery_date']}")
    c.setFont('Helvetica-Bold',10)
    c.drawString(42,622,'SKU');c.drawString(125,622,'Product');c.drawRightString(420,622,'Qty');c.drawRightString(490,622,'Unit CAD');c.drawRightString(565,622,'Total')
    c.line(42,617,568,617)
    total=0;y=597
    for r in lines.itertuples(index=False):
        if y<80:
            c.showPage(); y=750
        amount=float(r.qty_ordered)*float(r.unit_cost_cad);total+=amount
        c.setFont('Helvetica',9)
        c.drawString(42,y,r.sku[:15]);c.drawString(125,y,str(getattr(r,'item_name',r.sku))[:38]);
        c.drawRightString(420,y,str(r.qty_ordered))
        c.drawRightString(490,y,f'{r.unit_cost_cad:.2f}')
        c.drawRightString(565,y,f'{amount:.2f}')
        y-=23
    c.line(42,y-5,568,y-5)
    c.setFont('Helvetica-Bold',12);c.drawRightString(565,y-25,f'Total: CA${total:,.2f}')
    c.setFont('Helvetica',9)
    c.drawString(42,y-51,'Items are ordered, not received. Do not increase stock until goods are verified.')
    c.save();return f.getvalue()


def pdf_text(data:bytes)->str:
    try:
        import fitz
        doc=fitz.open(stream=data,filetype='pdf')
        return '\n'.join(page.get_text('text') for page in doc)
    except Exception as exc:
        raise ValueError(f'Could not read this PDF: {exc}') from exc


def image_text(data:bytes):
    try:
        import pytesseract
        img=Image.open(io.BytesIO(data)).convert('RGB')
        img=ImageOps.autocontrast(img)
        return pytesseract.image_to_string(img,config='--psm 6')
    except Exception as exc:
        raise ValueError('Photo reading needs Tesseract OCR installed on this computer. '
                         f'Use the editable invoice CSV instead. Details: {exc}') from exc


def parse_template_text(text:str,supplier_id:str,invoice_no:str,invoice_date:str)->pd.DataFrame:
    """Deliberately conservative parsing: accepts only clear pipe-delimited line format.

    Wholesaler invoices have different layouts. Raw OCR can be edited before import;
    unrecognized lines are not silently invented or posted.
    """
    records=[]
    pat=re.compile(r'^\s*LINE\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|\s*(\d+(?:\.\d{1,4})?)\s*$',re.I)
    # Some digital invoices expose fixed-width columns rather than pipe delimiters.
    column_pat=re.compile(r'^\s*([A-Za-z0-9-]{4,})\s{2,}(.{4,}?)\s{2,}(\d+)\s{2,}\$?(\d+(?:\.\d{2,4})?)\s*$',re.I)
    for row in text.splitlines():
        match=pat.match(row.strip()) or column_pat.match(row.rstrip())
        if match:
            code,description,qty,cost=match.groups()
            records.append({'invoice_no':invoice_no,'invoice_date':invoice_date,
               'supplier_id':supplier_id,'line_no':len(records)+1,'supplier_sku':code.strip(),
               'description':description.strip(),'qty_billed':int(qty),
               'qty_received':int(qty),'unit_cost_cad':float(cost),'best_before':''})
    return pd.DataFrame(records,columns=['invoice_no','invoice_date','supplier_id','line_no',
             'supplier_sku','description','qty_billed','qty_received','unit_cost_cad','best_before'])


def read_invoice_attachment(data:bytes,filename:str,supplier_id:str,invoice_no:str,invoice_date:str):
    name=filename.lower()
    if name.endswith('.csv'):
        return pd.read_csv(io.BytesIO(data),dtype={'supplier_sku':str})
    if name.endswith('.pdf'):
        text=pdf_text(data)
        if not text.strip():
            try:
                import fitz
                doc=fitz.open(stream=data,filetype='pdf')
                pages=[]
                for page in doc:
                    from PIL import Image
                    pix=page.get_pixmap(matrix=fitz.Matrix(2,2))
                    pages.append(image_text(pix.tobytes('png')))
                text='\n'.join(pages)
            except Exception as exc:
                raise ValueError(f'Scanned PDF needs local Tesseract OCR: {exc}')
    elif name.endswith(('.png','.jpg','.jpeg','.webp')):
        text=image_text(data)
    else:raise ValueError('Use CSV, PDF, JPG, PNG or WEBP invoices.')
    return parse_template_text(text,supplier_id,invoice_no,invoice_date)
