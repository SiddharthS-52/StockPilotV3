# ADR 0006 — Pure domain, repository ports and a Store service

- **Status:** accepted (implements plan step 1.8)
- **Date:** 2026-12-28
- **Code:** `backend/app/domain/` (rules), `backend/app/services/` (use cases and ports), `backend/app/synthetic/` (demo data); tests `test_architecture.py`, `test_contracts.py`, `test_ported_v2.py`, `test_store_parity.py`.

## Context

V2's `store.py` mixed SQL, validation and business rules in 850 lines, so none of it could be reused behind an API or tested without SQLite. Phase 2 puts a FastAPI service and PostgreSQL around the logic; Phase 4 lets an AI call it through tools. Those layers must not contain business rules.

## Decision

Three layers with one direction of dependency:

1. **`app/domain/`: pure rules.** Ledger, imports, receiving, lots, cost history, store clock, catalogue validation, purchase orders, dispositions, quarantine, pricing, markdowns, onboarding, documents, the decision engine. It imports only the standard library, pandas, numpy, pypdf and reportlab. It never imports services, a database, a web framework, an HTTP client or an AI library. A test scans for it.
2. **`app/services/`: use cases and ports.**
   - `ports.py` defines the repository interfaces (`LedgerPort`, `LotsPort`, `ValueHistoryPort`, `OrdersPort`, `InvoicesPort`, `QuarantinePort`, `MarkdownsPort`, `CatalogPort`) and `Repositories`, the bundle a store runs on.
   - `store.py` is the `Store` service: onboarding, daily files, invoices, counts, disposals, orders, prices, analysis, documents. Each operation is V2's behaviour rebuilt from the audited domain modules.
   - `engine_input.py` turns repository state into the frames the engine reads.
3. **Storage implementations.** The in-memory domain classes (`Ledger`, `LotBook`, `OrderBook`...) are the reference implementations and satisfy the ports. Phase 2 adds PostgreSQL repositories that must satisfy the same Protocols and pass the same contract tests: one line added to `FACTORIES` in `tests/test_contracts.py`.

## Why this shape

- **The reference implementations pin the rules.** A PostgreSQL repository is correct when it behaves like the in-memory one under the contract tests, including the frame shapes the engine depends on.
- **Services stay thin.** Anything that is a rule (rounding to case packs, minimum orders, the negative-stock check, who may be acknowledged) is in the domain and tested there; the Store only orchestrates and keeps multi-step operations all-or-nothing.
- **The API and AI layers get one door.** FastAPI handlers (Phase 3) and AI tools (Phase 4) call `Store` methods; tenant and permission checks wrap that door, and nothing else can reach the data.

## Evidence

- V2's 23 behaviour tests are ported to the `Store` (`tests/test_ported_v2.py`) and pass.
- A store onboarded through the new layers and analysed produces **exactly** the same output as V2's engine on V2's store, table by table (`tests/test_store_parity.py`), and the ported generator equals V2's apart from column names.
- A mutation check (10 deliberate breaks across the new modules) failed the tests each time.

## Known limits

- The in-memory repositories scan lists, which is fine for tests and demos but is not how PostgreSQL will work; indexes and set-based queries are Phase 2 work.
- Concurrency (two users posting at once) is a database concern: row locks and the unique constraints described in ADR 0003.
- `Store` is not yet tenant-aware; tenant and store scoping is added by the repositories and the API layer in Phase 2.
- Supplier performance data (V2 finding A8) is not captured yet; it is plan step 5.4.
