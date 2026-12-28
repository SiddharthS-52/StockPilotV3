# ADR 0001 — Launch decisions D1–D13

- **Status:** accepted
- **Date:** 2026-12-28
- **Decided by:** project owner (see `V3_BUILD_PLAN.md`, section 6)

| ID | Decision | Outcome |
|---|---|---|
| D1 | Hosting | **Vercel** for build and pilot. Move to AWS/GCP/Azure once clients onboard. Code must stay portable (ADR 0002). |
| D2 | Authentication | **Managed identity provider** (MFA, password reset, email verification included). Vendor chosen after the Phase 0 spike, against these criteria: works with FastAPI JWT verification, supports MFA/step-up, acceptable pricing at pilot scale, data location documented. |
| D3 | Quantities | **Decimal** `NUMERIC(12,3)` everywhere. |
| D4 | Multi-store | Schema carries `tenant_id` and `store_id` on every record from day one; transfers and multi-store UI come later. One store per tenant in the first UI. |
| D5 | PDF library | Replace PyMuPDF (AGPL) with a permissive library (`pdfplumber` / `pypdf`). |
| D6 | Invoice extraction | CSV and text-PDF first. Photos/scans only after testing on 20–30 real invoices. |
| D7 | WhatsApp provider | Evaluate Meta Cloud API direct vs a business solution provider (Twilio / 360dialog) on Canadian number support and price. Start business verification in Phase 0. |
| D8 | Job queue | **Postgres-backed queue**, no Redis at first. |
| D9 | Currency naming | Neutral column names (`unit_price`, `unit_cost`) plus per-tenant currency. |
| D10 | Billing | Manual invoicing for the pilot; Stripe before general launch. |
| D11 | AI models and prices | Model IDs and prices live in configuration, not code. Verify against the official pricing page before Phase 4. |
| D12 | Languages | **English only.** No i18n. |
| D13 | Repository | `github.com/SiddharthS-52/StockPilotV3`, trunk-based development, pull requests with CI. |

## Consequences

- D1 changes several blueprint assumptions (no always-on workers, no Redis, no system OCR binaries). See ADR 0002 and plan section 6A.
- D12 removes French/Quebec from the pilot scope. Revisit before onboarding any Quebec store (Law 25, language requirements).
- D2's vendor and the Postgres provider are still open and are decided from the Phase 0 spike (step 0.6).
