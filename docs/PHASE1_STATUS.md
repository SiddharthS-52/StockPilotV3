# Phase 1 status — stabilise and extract the V2 engine

Last updated: 2026-12-28

| Step | Item | Status |
|---|---|---|
| 1.9 | Vectorise `analyze()` (done first, see plan) | **Done.** `backend/app/domain/engine.py`; results identical to V2 (exact comparison, 11 equivalence tests); 10,000 SKUs in about 1.4 s vs. V2 ~43 s at 1,000. Details in `backend/README.md` |
| 1.1 | Ledger redesign ADR (append-only, import batches, reversals) | **Done.** ADR 0003 accepted 2026-12-28 with Q1-Q5 approved as recommended (`docs/adr/0003-inventory-ledger.md`); tested reference model `backend/app/domain/ledger.py` (19 tests, V2-comparison included) |
| 1.2 | Fix audit #1: exact SKU-set validation for "complete sales day" (also enables ADR 0003 Q1: complete-day files treat omitted SKUs as zero) | **Done.** `backend/app/domain/sales_import.py`, 27 tests incl. proof that V2 marks a junk-SKU file complete. Also fixes two adjacent defects: today's unfinished day was treated as complete, and a missing day was treated as zero sales (the "last complete day" marker now stops at the first gap). Q1 wording clarified in ADR 0003 |
| 1.3 | Fix audit #2: PO/invoice reconciliation | **Done.** `backend/app/domain/receiving.py`, 25 tests incl. proof of both V2 gaps (over-receipt accepted silently, unlisted invoice lines ignored while stock still increased); mutation-checked. Ledger gained atomic `post_many`. Not yet built: voiding a posted invoice (the ledger can already reverse entries; the invoice-level workflow comes with the approval engine in Phase 3) |
| 1.4 | Fix audit #3: lot creation on every receipt path | **Done.** `backend/app/domain/lots.py`, `receipts_import.py`, `receiving.py`; 29 new tests incl. proof that V2's daily CSV receipt of dairy creates no lot, and an end-to-end test where a CSV-received lot drives the engine's markdown suggestion. Rule: a short-life receipt never enters stock untracked (dated lot, required date on invoice/manual receiving, or an undated lot that raises an exception for bulk CSV). Also added V2's invoice-vs-CSV duplicate-receipt guard to V3 |
| 1.5 | Fix audit #4: cost history events | **Done.** `backend/app/domain/cost_history.py`; 29 new tests incl. proof that V2 overwrites cost in three places with no history and records no actor anywhere; 11 mutations caught. Every cost write path (invoice, daily receipts file, manual, reversal) now leaves an event with old value, new value, source, effective date, actor and a link to the receipt. Selling price uses the same history class (`PriceBook`); its never-below-cost guard and the approval requirement for manual changes arrive with pricing and the workflow engine |
| 1.6 | Fix audit #5: store-aware dates | **Done.** `backend/app/domain/store_clock.py`, ADR 0004; 38 tests incl. proof that V2 stamps a count with the server's date (Oct 24 for a store still on Oct 23), the same calculation run under UTC, Pacific, Eastern and Japan process zones, both 2026 daylight-saving changes, and a code scan that fails the build on any bare `date.today()`. The engine no longer defaults to the server date |
| 1.7 | Decimal quantities and neutral currency names (D3, D9) | Not started |
| 1.8 | Extract the rest of the domain (ledger, calendar, documents) and repository interfaces | Started: engine extracted; store logic not yet |
| 1.10 | Replace PyMuPDF (AGPL); move barcode decoding to the browser | Not started |

## Notes

- The new engine reads only a window of history (90 days before the last complete sales day plus everything after the stock baseline). Repositories in Phase 2 should fetch just that window instead of the full movement history.
- Equivalence is the safety net for the refactor. The engine keeps V2's current quirks until the step that fixes each one, so every behaviour change shows up as a deliberate test change rather than hiding inside a performance change.
