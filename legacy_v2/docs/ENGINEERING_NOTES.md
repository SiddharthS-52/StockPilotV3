# Engineering & Decision Rules (V2)

This is a local *single-store* transactional prototype. `stockpilot/store.py` manages state with SQLite; `stockpilot/logic.py` produces deterministic recommendations. Business rules are separated from Streamlit so they can be tested without a browser.

## Inventory and transaction integrity

`inventory_history` records historical snapshots and is validated on onboarding. `baseline` is the last common verified inventory day for each SKU. `movements` records historical sales/receipts for analysis and **post-baseline** inventory changes for stock calculations. Only movements after the baseline are added to the baseline; older records are not counted again.

`source` and stable `movement_id` values protect against double-posting daily files. Daily CSV rows aggregate by day/SKU using quantity-weighted costs or selling prices, and UPSERT replaces the prior value. Unknown POS SKUs are staged, not posted. Invoice lines can only post once and are checked for duplicate receipts against the daily CSV. Physical counts insert a signed inventory adjustment. Waste, donation and confirmed surplus sales are explicit movements.

`movement_lots` optionally links owner-verified disposal to a particular dated lot; ordinary POS sales do not identify the lot, so the remaining unverified per-lot allocation is an **FEFO estimate**. Inventory units remain the primary authoritative stock ledger.

## Data health

Issue sources are split into accepted master-data checks (`unit_cost_cad`, duplicate barcodes) and quarantined untrusted source rows (`staged_issues`). The data score is a bounded, transparent heuristic of unknown-sales share, missing-cost items, impossible source counts and barcode collisions; it is **not** a financial audit opinion.

Each issue gets an indicative `impact_cad` to sort the first 20 fixes. A successful verified fix updates the catalog, stages resolution or inserts an appropriate stock/sale movement. Re-scoring is dynamic.

## Demand and reorder logic

The sales pace per SKU combines **40% seven-day daily average + 60% 28-day daily average** using the last complete sales day. Zero-sales days need full-store input to be counted as complete. Inventory days of cover is `current_units / expected_daily_units`. Category policies define low, target and high days, lead time, margin, and selective date tracking.

Suppliers have their own order weekdays, delivery weekdays, cutoff, minimum spend and lead days. The engine computes the next legal order day and the next scheduled delivery at least the longer of product-category or supplier lead time after that order day.

The target is based on expected daily sales times `(target cover days + days to next delivery)`. An order is suggested if inventory position (including approved incoming PO quantities) is below the projected low threshold at that delivery date. Quantities are rounded up to the preferred supplier's case pack. A pending draft PO does not increase incoming stock; only placed/partially received POs contribute expected incoming quantities. A supplier minimum is checked **before marking a PO placed**. The UI does not automatically transmit POs.

## Silent stockouts / counts

A product is a candidate when it normally sells more than about one unit daily over 28 days, has positive recorded inventory, and records zero sales over its configured most recent completed days. This is a *suspicion*, not a confirmed theft, empty shelf or demand loss.

The daily suggested physical count list ranks up to 10 items by silent-stockout suspicion, inventory and unit cost, earlier discrepancies and stockout urgency. Verified counts update stock by the signed observed-minus-expected difference.

## Perishables / markdowns

Only categories with `track_dates=1` require date entry on receiving. Batches with dates approaching within five days get a simple heuristic markdown suggestion (10%, 25%, 35% near the best-before date, capped by the category setting). These aren't statistically optimized markdowns. Estimated at-risk quantities use FEFO and demand pace. Dates alone do not validate food safety.

Prepared label PDFs contain item/SKU, old/new price, lot reference and a prominent POS-must-match statement. Preparing a label does not reprice the product master or reduce inventory. A verified donation, waste or surplus sale reduces stock and retains an audit record. There is no marketplace connection.

## Margin guardrails

Gross margin = `(ex-tax retail selling price - latest known ex-tax unit cost) / ex-tax retail selling price`. If margin falls more than ~1.5 percentage points below category target, the engine computes a target recovery price. Price-sensitive items cap suggested increases at approximately 3%, others at 15% per review. Actual approved price changes require owner confirmation and separately updating the POS; automatic elasticity/competitor pricing is not claimed. Regular prices below verified cost are blocked (special clearance markdowns follow a separate path).

The estimated monthly gain assumes unchanged sales quantities and is **not** presented as realized profit. The dashboard separately reports actual recorded surplus sales, waste cost and donation quantities for the current month.

## Known limitations before real store deployment

1. Inventory, POS, supplier and lot imports need retailer-specific connector mappings and robust handling of returns, transfers, shrinkage, tax and partial shipments.
2. Supplier order cutoffs are used for **recommendations**, but marking an order placed is a manual attestation; the app cannot confirm vendor acceptance.
3. The optional OCR supports local Tesseract and deliberately conservative parsing. Many real supplier layouts require custom line extraction or manual corrections.
4. Scanner camera decoding depends on `pyzbar` and the system ZBar installation; scanner-keyboard entry is the guaranteed fallback.
5. The local username/password gate is unsuitable for production security. A hosted product needs proper identity, authorization, encrypted storage, HTTPS, logging and backup controls.
6. Unit costs are latest recorded costs, not a full FIFO or weighted-average accounting ledger. GST/HST and accounting integration are not calculated.
7. The simulation includes product categories and plausible activity, but supplier schedules, demand, shelf life and price points are illustrative, not validated Canadian industry benchmarks.

## Development and validation

```bash
python generate_sample_data.py
python -m pip install -r requirements-dev.txt
python -m pytest
python -m streamlit run app.py
```

The tests cover generated inventory reconciliation, mixed categories, suspicious zero-sales, quality scoring, import idempotency, invoice posting safeguards, date requirements, physical counts, supplier case packs/minimum orders, markdown and price separation, cost and barcode fixes, the invoice PDF parser, and three-file V1-style onboarding.
