# StockPilot V2 — Smart Inventory & Profit Advisor

**One grocery store. One dashboard. Clear daily actions.**

StockPilot is a local Streamlit app for the owner of **one independent Canadian grocery and household/hardlines shop**. It uses sales, received purchases, and inventory to recommend what to buy, what to check, what to stop buying, and what might need markdown or repricing. No AI assistant, no external API key, no multi-store controls, and no automatic supplier purchasing.

The first launch loads a ready-to-use **synthetic Canadian grocery store** with 10 categories, 50 products, and a rolling 180-day history. It deliberately includes problems to investigate. You can also onboard your own files.

## Run it on your computer

**Requirements:** Python 3.10+ (Python 3.11 or 3.12 recommended) and an internet connection for the **first dependency installation**.

### Windows (recommended)

1. Unzip `StockPilot_Inventory_Advisor_V2.zip`.
2. Open the extracted `StockPilot_Inventory_Advisor_V2` folder.
3. Double-click **`run.bat`**. It creates a Python environment, installs requirements, and starts the site.
4. Open **http://localhost:8501** in your browser (if it does not open automatically).
5. Sign in with **username `owner` and password `demo123`**.

If Windows does not recognize Python, install it from [python.org](https://www.python.org/downloads/) and select **Add Python to PATH**. If the terminal window reports an install error, keep the window open and copy the error.

### macOS or Linux

From Terminal inside the folder:

```bash
chmod +x run.sh
./run.sh
```

Go to **http://localhost:8501**, then sign in with `owner` / `demo123`.

### Manual startup

```bash
python -m venv .venv
# Activate this environment:
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py --server.address 127.0.0.1 --server.port 8501
```

Stop the server with **Ctrl+C**. The local SQLite database automatically persists between runs at `data/stockpilot_v2.sqlite3` (unless the `STOCKPILOT_DB_PATH` environment variable overrides it).

> **Important security note:** This is a local demonstration, not a secure publicly hosted service. The default login is only a convenience gate. Set `STOCKPILOT_USERNAME` and `STOCKPILOT_PASSWORD` for a private machine; do not expose this development server to the public internet without real authentication, TLS, backups, and access controls. The launcher binds only to `127.0.0.1` by default.

## What is on the single screen?

The **six simple KPIs** at the top are followed by **Today's next steps**. Choose an action and complete its guided process right on the page. Category health and product diagnostics stay below the action area.

| Action | What the owner does |
|---|---|
| **Fix data problems** | See the data health score, missing costs, unidentified sales, invalid counts, and duplicate barcodes; resolve the 20 highest-impact issues first. |
| **Receive and check bills** | Upload an invoice CSV/PDF/photo, review extracted item lines and quantities, check shortages or cost changes, then confirm what physically arrived. |
| **Check suspicious shelves** | Investigate items with unusual zero-sales days despite recorded stock; count approximately 10 prioritized products and correct discrepancies. |
| **Prepare supplier orders** | Review recommendations grouped by supplier; account for delivery days, lead times, cases and minimum order value; create and approve a PO PDF. |
| **Rotate / discount dated stock** | Review only selected short-life batches, prepare owner-approved reduced-price labels, and record donation/waste/surplus sales. |
| **Review prices and margins** | Compare unit costs and selling prices with category margin targets; approve controlled regular price changes. |
| **Settings & data** | Change category policies and supplier schedules, add suppliers, assign product supplier codes, and download all synthetic CSVs. |

Nothing posts to inventory without its intended action: placing a PO **does not** increase stock; receiving a verified invoice **does**. Preparing a discount label does **not** change the POS or reduce stock. Recording a confirmed donation, waste event, or surplus sale **does** reduce stock. All financial recommendations distinguish estimates from confirmed transactions.

## The synthetic store included

The generator creates **180 daily snapshots for each of 50 SKUs**, plus line-level sales, actual receipt events, a product master, and nine suppliers (including wholesale, DSD, and cash-and-carry).

Categories include dry fruits, rice, snacks/beverages, canned goods, dairy/eggs, bakery/sandwiches, deli/chilled, household cleaning, kitchenware, and hardware/home goods.

It intentionally creates:

- Low-stock, excess-stock, **mixed**, and healthy category conditions.
- Normally fast-selling items that abruptly stop selling, despite system stock remaining.
- Duplicate barcodes, products without cost, unknown POS sales, and staged impossible count records.
- Dated batches approaching their best-before date, plus markdown opportunities.
- Recent vendor cost changes, category margin gaps, and supplier order constraints.
- **Four pending invoice examples**, including an illustrative short shipment and a cash-and-carry receipt.

The starting store is an **intentionally imperfect demonstration**. Fixing the problems will change the displayed score and recommendations. Use the sidebar to **Reset demonstration data** whenever you want to begin again.

`sample_data/` contains 12 CSVs plus a sample PDF. The files packaged with this release are dated around **23 October 2026**. On your own computer, the app regenerates the demo around the current Canadian date at first launch; its **Download example files** sidebar generates date-aligned templates. To refresh the packaged CSVs directly, run:

```bash
python generate_sample_data.py
```

See `docs/DATASET_GUIDE.md` for every file and column.

## How an owner uses it tomorrow morning

1. **Open StockPilot**, look at the six KPIs, and read **Today's next steps**.
2. **Fix urgent record errors** (especially unknown items and missing costs) to improve recommendations.
3. **Review invoices / enter goods received**, making sure billed and physically delivered quantities are correct. Short-life items ask for a best-before date; cans and household items do not.
4. **Count suspicious products** identified by silent-stockout checks or the daily count shortlist. Use a barcode scanner that types into a field, or optionally the camera (see below).
5. **Prepare supplier orders** and mark them placed *after actually ordering*. Orders remain separate from physically received stock.
6. **Review expiring lots and suggested discounts**, print labels only after verifying POS prices, and record confirmed waste/donation/surplus transactions.
7. **Review margin warnings**, approve retail-price changes, and update the real POS to match.
8. Upload the next day's **sales CSV** and any received purchase CSV. There is **no recurring inventory upload** requirement.

The purchase, receipt, waste and adjustment ledger follows:

```text
Current Stock = Last Verified Stock + Received Units - Sold Units
                - Waste - Donations - Surplus Units + Signed Count Adjustments
```

This extends the original V1 invariant without compromising it.

## Your own store's data

The sidebar allows onboarding using the **same three essential types of CSVs as V1**: `sales_history.csv`, `purchases_history.csv` and `inventory_history.csv`. The optional `products.csv`, `suppliers.csv`, `supplier_items.csv`, `category_policies.csv`, and `opening_lots.csv` enable richer V2 workflows. You may also enter suppliers and item mappings in the **Settings & data** workflow.

Historical inventory must reconcile with historical receipts and sales, and all SKUs must have a snapshot on the same final baseline date. A failed import is rejected rather than modifying your saved store. V1 SQLite databases are **not automatically migrated**; export/import the historical CSVs to onboard them in V2.

After initial setup, daily input CSVs need only:

```text
# Daily sales
 date,sku,units_sold,unit_price_cad

# Daily goods received
 date,sku,units_received,unit_cost_cad
```

Prices/costs may be omitted for known products when already recorded in the product master; unknown **sales** items must include a price so StockPilot can quarantine them for matching. Unknown supplier receipt items require item matching first, rather than being silently assigned.

- **Daily imports replace** matching `date + SKU + movement type` values; repeating an import does not double-count it.
- An invoice cannot post a receipt for the same `date + SKU` already received through the daily CSV, and vice versa. Correct duplicates first.
- Dates for new movements must be after the initial stock baseline.
- To make zero-sales alerts reliable, daily POS files should cover the **entire store**, including zero-sales SKU rows. The app advances the `last complete sales day` marker only for a full-SKU file.
- Import corrections after physical counts may require re-verifying later counts.

## Invoice photo/PDF reading — what really works

**Electronic CSV invoices:** Supported, using the downloadable `invoice_lines_example.csv` format.

**PDF with selectable text:** The included `sample_wholesaler_invoice.pdf` works out of the box. Other suppliers may use different formats. StockPilot supports explicit structured lines and some fixed-width table layouts. If parsing is uncertain, review/edit the lines manually.

**Photos and scanned PDFs:** Reading requires [Tesseract OCR](https://github.com/tesseract-ocr/tesseract) installed **on your own machine** and accessible on `PATH`. Installing only Python's `pytesseract` package is not enough. If Tesseract is missing or the scan can't be recognized, use the editable invoice template; no uncertain OCR data is silently posted.

You must manually **upload** the invoice file. Email inbox monitoring/forwarding and supplier portal integrations are not connected in this release. Neither the OCR nor the order engine uses a conversational AI assistant.

## Barcode scans and phones

The stock-count field supports a standard barcode reader that behaves like a keyboard, a mobile scanner keyboard, or a typed SKU/barcode. An **optional** camera control attempts to decode barcodes via `pyzbar`; on some macOS/Linux machines that also requires installing the system `zbar` library. If camera decoding fails, manual/scanner-keyboard entry still works.

The default launcher deliberately binds only to **localhost on your own computer**. A separate phone cannot load `localhost:8501` from its own browser. Using a phone as a scanner keyboard paired to the computer works without exposing the website; hosting on a trusted local network requires separate networking/security configuration and is **not** turned on by default.

## Important boundaries

- No multi-store support, multi-tenant accounts, AI assistant, automated supplier ordering, POS write-back, competitor-price integration, email inbox access, or live surplus marketplace API.
- No claims that a **suspected** silent stockout proves a lost sale; an unexpected zero-sales pattern means **check the shelf**.
- Per-batch inventory from generic POS sales uses an **estimated first-expiring-first-out** depletion rule. Explicitly verified lot-specific disposals are recorded exactly; physical counting remains important.
- **Best-before** is not the same as an expiration date, and an automated discount is not a food-safety approval. The store remains responsible for food safety, donations, and labeling.
- Realized revenue, recorded waste and confirmed transactions are separate from **potential** avoided purchases, cost exposure, estimated markdown recovery, and expected margin improvements.
- Monetary calculations are in **CAD**. GST/HST tax classes are recorded for review, not automatically calculated. Forecast calculations assume that product availability and recent recorded sales are broadly informative; they cannot fully infer lost demand while an item is out of stock.

## Behind the scenes / testing

This is a traditional Python rules engine using Streamlit + pandas + SQLite. The code is organized as:

```text
app.py                      owner-facing one-screen Streamlit website
stockpilot/config.py        categories, suppliers, 50 reference products
stockpilot/synthetic.py     180-day reconciled demo generator
stockpilot/store.py         SQLite, imports and owner-approved stock actions
stockpilot/logic.py         alerts, supplier ordering, expiries, pricing, data score
stockpilot/documents.py     invoice OCR/text parsing, PO PDFs, markdown labels
sample_data/               complete synthetic dataset and sample invoice PDF
tests/                     test suite for reconciliation, duplicates and decisions
docs/                      file specification and architecture notes
run.bat / run.sh           local startup scripts
```

Run automated tests with:

```bash
python -m pip install -r requirements-dev.txt
python -m pytest
```

The data engine and document generation are testable independently of Streamlit. The sample app is a **prototype**, not a certified POS/accounting/food-safety system. Back up the `data/` directory before replacing your store data.
