# Phase 1 exit report

Date: 2026-12-28. Gate (plan section 8): *original 23 tests (ported) + new regression tests for audit issues #1–5 and A1/A3 pass; engine usable as a library.*

## Result: gate met

| Gate item | Evidence |
|---|---|
| Original 23 tests ported | `backend/tests/test_ported_v2.py` (23 tests, same names and intent, run against the `Store` service). V2's own 23 tests still pass unchanged in `legacy_v2/` |
| Audit #1 sales-day validation | `test_sales_import.py` (27): junk-SKU file marked complete by V2, partial in V3; unfinished days and gaps never complete |
| Audit #2 PO/invoice reconciliation | `test_receiving.py` (25): over-receipt, unordered lines, short shipments; V2's silent acceptance proven |
| Audit #3 lots on every receipt path | `test_lots.py` (29): V2's CSV receipt created no lot; V3 creates a dated lot, or an undated lot with an exception |
| Audit #4 cost history | `test_cost_history.py` (29): every cost write leaves an event with old/new value, source, date, actor |
| Audit #5 store-aware dates | `test_store_clock.py` (38): UTC/Pacific/Eastern/Japan server zones, both DST changes, code scan for bare `date.today()` |
| A1 mutable ledger | ADR 0003, `test_ledger_model.py` (19) and the receiving/lots/ported tests: reversals and revisions instead of overwrites |
| A3 integer-only units (and A7 currency names) | `test_currency_and_quantities.py` (34): exact decimals, neutral names, currency as configuration |
| Engine usable as a library | `app/domain/engine.py`: no Streamlit, no SQLite; 10,000 SKUs in about 1.4 s; exact equivalence with V2 (`test_engine_equivalence.py`); fed from the ledger through `Store.analyze()`; layering enforced by `test_architecture.py` |
| End-to-end equivalence | `test_store_parity.py`: a store built through the V3 layers analyses exactly like V2's, every table |

## Phase 1 items by finding

| Finding | Status |
|---|---|
| A2 scale | Fixed (step 1.9) |
| A3 decimals | Fixed (step 1.7) |
| A4 destructive onboarding | Fixed: onboarding builds a new store and fails whole (`Store.onboard`) |
| A5 server-side barcode decoding | Fixed: decoding moves to the browser, server logic in `barcodes.py` (step 1.10) |
| A6 AGPL PyMuPDF | Fixed: pypdf; licence gate in CI (step 1.10) |
| A7 currency in names | Fixed (step 1.7) |
| A8 no supplier performance data | **Open, planned for step 5.4.** Orders and receipts now carry the dates and quantities needed, but no metrics are computed yet |

## Not part of Phase 1, so not done

Tenant/store scoping, PostgreSQL repositories, authentication, the API, workflows and approvals, the dashboard, AI and WhatsApp (Phases 2–6). Manual cost and price changes record `approved_by` but are not yet approval-gated (Phase 3).

## Open Phase 0 items still owed by the owner

Vercel account and live deployment checks (L1–L5 in `spikes/vercel-fastapi/FINDINGS.md`), Meta/WhatsApp business verification, OpenAI projects, domain, real supplier invoices, and the auth-vendor and Postgres-provider choices.
