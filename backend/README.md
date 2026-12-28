# StockPilot V3 backend

Currently only the pure business-logic layer (`app/domain/`). The API, database, workflow and AI layers arrive in later phases (see `../V3_BUILD_PLAN.md`).

## `app/domain/engine.py` (plan step 1.9)

A faster version of V2's `legacy_v2/stockpilot/logic.py` that returns **identical results**.

| SKUs | V2 engine | This engine |
|---:|---:|---:|
| 200 | 0.79 s | 0.05 s |
| 500 | 4.3 s | 0.10 s |
| 1,000 | 14.4 s (43 s with full history) | 0.16 s |
| 5,000 | est. tens of minutes | 0.72 s |
| 10,000 | est. hours | 1.4 s (2.5 s with a 60-day-old stock baseline) |

Measured with `python scripts/benchmark_engine.py 200 500 1000 5000 10000 --legacy-up-to 1000` on a developer laptop using synthetic data (the 50-SKU store replicated). Real stores will differ; re-run on pilot data.

What changed: one group-by pass instead of per-SKU DataFrame filters, dict lookups instead of per-row `.loc`, a supplier-schedule cache, and a date window on movements (only the last 90 days before the last complete sales day, plus everything after the stock baseline, can influence a result).

Later steps changed, on purpose and each with its own tests: no server-local `date.today()` default (step 1.6), and in step 1.7 exact decimal quantities (integer thousandths internally, float64 in results, suggested orders still whole units/cases) and neutral money column names. The equivalence tests map V2's `*_cad` names and int dtypes to the new shape and still require every value to match exactly.

## Other domain modules

- `app/domain/ledger.py`: reference model of the append-only inventory ledger (ADR 0003).
- `app/domain/sales_import.py`: daily sales file validation and posting (audit fix #1). A day is complete only if the file lists every catalogue SKU (unknown SKUs never count) or the uploader declares it a full-store file, the day has ended, and every earlier day is complete too.
- `app/domain/receiving.py`: purchase-order / invoice reconciliation (audit fix #2). Compares ordered, billed and physically received quantities and prices; findings are `error` (cannot post), `needs_ack` (over-receipt, unordered item, price change over 10%: a person must acknowledge it), `warning` (short shipment with its value, small price change, no order linked) or `info`. Only received quantities change stock, and a receipt posts all lines or none.

- `app/domain/lots.py`, `app/domain/receipts_import.py` (audit fix #3): expiry lots for short-life stock. Dated receipts make dated lots; invoice and manual receiving require the date; a bulk daily receipts file without a date still posts the stock but creates an undated lot that shows up as an exception until a date is entered. Re-uploads void superseded lots instead of deleting them, and `LotBook.to_frame()` feeds the engine's expiry and markdown logic.

- `app/domain/cost_history.py` (audit fix #4): append-only history of product cost (and price). The current cost is derived from events (old value, new value, source, effective date, actor, link to the receipt). A late-entered older invoice fixes history without overwriting a newer cost; re-uploading a file at the same cost is silent; reversing a receipt reverts the cost it set; an actor is mandatory.

- `app/domain/store_clock.py` (audit fix #5, ADR 0004): the store's own clock. Explicit IANA time zone, timezone-aware instants only, business date with optional rollover, `engine.analyze_now(store, clock)`. No domain code may read the server clock; a test scans for it.
- `app/domain/currency.py`, `app/domain/store_settings.py`, `app/domain/legacy_names.py` (decisions D3, D9): currency is explicit store configuration and never part of a column name; `legacy_names.py` is the only place `*_cad` names may appear (a test enforces it) and maps V2 data and CSV headers during migration.
- `app/domain/invoice_text.py`, `app/domain/barcodes.py` (step 1.10, ADR 0005): invoice CSV and text-PDF reading with `pypdf` (BSD; replaces AGPL PyMuPDF) and safety limits, parsed lines never claim a received quantity; barcode cleaning, GTIN check digits and product lookup (decoding itself happens in the browser). `tests/test_licenses.py` fails the build on any AGPL/GPL dependency.
- `app/domain/{catalog,purchase_orders,dispositions,quarantine,invoices,pricing,markdowns,onboarding,documents}.py` (step 1.8): the rest of V2's store rules as pure code. `app/synthetic/` is V2's demo-data generator, ported (identical output, neutral names).
- `app/services/` (ADR 0006): repository interfaces (`ports.py`), in-memory implementations, and the `Store` service that runs a whole store through them (`Store.onboard(...)`, `store.import_daily_sales(...)`, `store.post_invoice(...)`, `store.analyze()`). Phase 2's PostgreSQL repositories must pass `tests/test_contracts.py`.
- `migrations/` and `app/persistence/` (Phase 2, ADR 0007): the PostgreSQL schema (Alembic, plain SQL run as the owner role), per-transaction tenant context, role provisioning. The only place a database driver may be imported. Database tests live in `tests/db/` and need a PostgreSQL server (`TEST_DB_ADMIN_URL`, or an embedded one; see `docs/PHASE2_STATUS.md`).
- `app/api/` and `app/domain/permissions.py` (step 2.4, ADR 0007): FastAPI layer, token verification, the permission matrix. Only this package may import the web stack. API tests need a database like the others (`tests/api/`).

## Tests

```bash
python -m pip install -r requirements-dev.txt
python -m pytest
```

- `tests/test_engine_equivalence.py` runs V2's engine (the oracle, imported from `../legacy_v2`) and this engine on the same data and requires every output table and summary value to match **exactly**: the demo store, four worked stores (daily POS files, posted invoices including a late dairy delivery, placed orders, physical counts, lot-specific disposals, price and policy edits) at several as-of days and cut-off times, a V1-style store with no suppliers, and a 200-SKU store.
- `tests/test_engine_performance.py` keeps catalogue sizes of 5,000 and 10,000 SKUs within seconds.

The equivalence tests were mutation-checked: deliberately breaking the velocity blend, the lot received-date rule, explicit lot removal, the 14-day cost window and the supplier schedule cache each makes them fail.
