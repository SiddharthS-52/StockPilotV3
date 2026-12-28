# Synthetic Data Guide — StockPilot V2

The included sample store simulates **one** independent Canadian retail location with **10 categories × 5 products** and **180 days** of recorded daily activity. All sales, stock and purchase unit values are integers; all monetary amounts are in **CAD**. Synthetic data is reproducible with seed `314159` using `python generate_sample_data.py`.

The files bundled in this release end their historical period on **2026-10-22** and use **2026-10-23** as an example next day. If you run the app on another date, its *internal first-launch demo* is regenerated from the current Canadian store date. The sidebar's example download files are also regenerated for that date.

## File directory

| File | Rows in original demo (approx.) | Required columns / purpose |
|---|---:|---|
| `products.csv` | 50 | `sku`, `item_name`, `category`, `barcode`, `unit`, `unit_price_cad`, `unit_cost_cad`, `price_sensitive`, `tax_class` |
| `suppliers.csv` | 9 | `supplier_id`, `supplier_name`, `supplier_type`, `order_weekdays`, `delivery_weekdays`, `order_cutoff`, `minimum_order_cad`, `lead_days` |
| `supplier_items.csv` | 50 | `supplier_id`, `supplier_sku`, `sku`, `case_pack`, `last_case_cost_cad`, `preferred` |
| `category_policies.csv` | 10 | `category`, `low_days`, `target_days`, `high_days`, `lead_days`, `target_margin`, `track_dates`, `silent_zero_days`, `max_markdown_pct` |
| `sales_history.csv` | ~13,779 | `date`, `transaction_id`, `sku`, `category`, `item_name`, `barcode`, `units_sold`, `unit_price_cad` |
| `purchases_history.csv` | ~857 | `date`, `receipt_id`, `sku`, `supplier_id`, `units_received`, `unit_cost_cad` |
| `inventory_history.csv` | 9,000 | `date`, `sku`, `opening_stock_units`, `closing_stock_units` |
| `opening_lots.csv` | Variable | `lot_id`, `sku`, `received_date`, `best_before`, `starting_units`, `source_ref` |
| `invoice_lines_example.csv` | 9 | `invoice_no`, `invoice_date`, `supplier_id`, `line_no`, `supplier_sku`, `description`, `qty_billed`, `qty_received`, `unit_cost_cad`, `best_before`, `sku` |
| `data_quality_examples.csv` | 21 | `issue_id`, `issue_type`, `source_ref`, `sku`, `date`, `description`, `reported_qty`, `unit_price_cad`, `reported_onhand`, `status` |
| `daily_sales_example.csv` | 50 | `date`, `sku`, `units_sold`, `unit_price_cad` |
| `daily_purchases_example.csv` | Variable | `date`, `receipt_id`, `sku`, `supplier_id`, `units_received`, `unit_cost_cad` |
| `sample_wholesaler_invoice.pdf` | 1 PDF | Human-readable and extractable sample containing invoice line codes, quantities and prices |

### Useful definitions

**Barcode:** An identifier used to scan a product; two products share one barcode intentionally in the demonstration for cleanup.

**Supplier SKU:** The wholesaler's own product code, which may not match the store's SKU. Accepted matches are stored so future invoices can be identified.

**Case pack:** Number of individual selling units per supplier case. Supplier orders are rounded up to whole cases.

**Order weekdays / delivery weekdays:** Comma-separated Python-style weekday numbers (`0` = Monday, `6` = Sunday). The cutoff is local time in 24-hour `HH:MM` format.

**Price-sensitive:** `1` for staples whose proposed price increases should be more conservative; `0` otherwise. It is a configurable assumption, not a measured competitor-price index.

**track_dates:** `1` for short-life categories that ask for best-before dates on receiving; `0` for categories where the extra work is deliberately avoided.

**qty_billed vs qty_received:** Distinct values. Only physically confirmed `qty_received` enters inventory. The difference is a potential supplier discrepancy, not an automatically proven overcharge.

**unit_cost_cad:** Unit cost before sales tax. Blank on two demo products to exercise the data cleanup wizard. Do **not** silently use retail selling price as cost.

## Data integrity invariants

For each historical SKU-day:

```text
closing_stock_units == opening_stock_units + units_received - units_sold
closing_stock_units >= 0
```

The generator first creates realistic sales demand and sparse deliveries, then **derives** inventory closes from those movements. It also ensures that the following day's opening balance equals the previous day's closing balance.

For subsequent operations:

```text
current_units = verified_baseline + post_baseline_receipts
                - post_baseline_sales - waste - donations - surplus_sales
                + signed_count_adjustments
```

Daily imported quantities overwrite existing values keyed by `date + SKU + movement type`. The same invoice cannot be approved twice. The app prevents duplicate supplier receipts imported from invoice and purchase CSV for the same date and SKU.

## Which demo problems are deliberate?

- Several understocked SKUs stop being replenished late in the simulation.
- Several SKUs receive unusual large deliveries, causing overstock.
- Three popular items have zero recorded sales in the most recent days while on-hand quantity stays positive.
- Two SKUs have no catalog or recorded historical cost.
- Two SKUs have the **same** barcode.
- Sixteen unknown POS sales lines and five negative raw stock readings are placed in a **staging** table. These bad records are deliberately **excluded from the accepted inventory ledger**.
- Short-life products have example lots with future best-before dates and possible sell-through risk.
- Some real historical supplier costs change recently, creating proposed margin repairs.
- There are pending dairy, cleaning, bakery and cash-and-carry invoices that require owner verification.

The inventory history itself remains valid even with these example mistakes. That distinction is important: data-health issues must never be quietly treated as accepted stock.

## Practical onboarding advice

Use **all three core history files** on initial onboarding. You can omit richer masters initially, but supplier orders and precise invoice mapping require adding supplier and product data in Settings. Future daily uploads need only current sales and confirmed purchase receipts. Keep stable SKUs and date format `YYYY-MM-DD` across files.

For synthetic scenario changes, edit `stockpilot/config.py` and `stockpilot/synthetic.py`, then regenerate files and rerun tests. Do not independently randomize opening, sales and ending stock columns or the reconciliation will break.
