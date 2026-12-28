# StockPilot V3 — Gap Analysis & Step-wise Build Plan

**Status (2026-12-28):** decisions D1–D13 are resolved (section 6). Phase 0 has started: this repository was created, V2 was copied unchanged into `legacy_v2/` and its 23 tests pass (Python 3.14). No V3 application code exists yet. The original V2 folder outside this repository is untouched.
**Inputs:** the V3 blueprint you pasted, plus a full read of V2 (`app.py` 818 lines, `stockpilot/*.py` ~1,740 lines, 23 tests, docs, sample data).

---

## 0. TL;DR

- V3 is **not an upgrade of V2, it is a new product that reuses V2's brain**. V2 is a single-user, single-store, SQLite/Streamlit prototype whose logic is genuinely good (deterministic, tested, explainable). V3 adds tenants, users, a real API, a workflow/approval engine, an AI layer and WhatsApp around that logic.
- The blueprint's architecture is sound. Its **schedule is optimistic** (14 weeks) and it **omits several things that will block a paid pilot** (billing, privacy/legal, PDF library licence, browser barcode scanning, scale of the engine, import-ledger redesign). Re-baselined estimate: **~20 weeks** to a monitored pilot, with a cut-list if you must hit 14.
- I verified all five "audit issues" in the blueprint against the V2 code: **all five are real** (section 2). I found **eight more** V2 problems the blueprint doesn't list (section 3). One of them (daily imports UPSERT movements) directly contradicts V3's "append-only ledger" rule and needs a design decision, not just a fix.
- **13 decisions** are needed from you before Phase 2 (section 6). Three are needed before any code: cloud region, auth build-vs-buy, integer vs decimal quantities.

---

## 1. What V2 is vs what V3 must be

| Area | V2 today | V3 target | Gap size |
|---|---|---|---|
| Hosting | Local, `127.0.0.1`, `run.bat` | Cloud containers, HTTPS, CDN/WAF | Large |
| Database | SQLite file, one store, `DELETE FROM` all tables on onboarding (`store.py:280-284`) | PostgreSQL, multi-tenant, RLS | Large |
| Users | One env-var username/password (`app.py:98-102`) | Registration, roles (owner/manager/staff), sessions, MFA for approvers | Large |
| API | None (Streamlit calls `store.py` directly) | FastAPI, authenticated, tenant-scoped | Large |
| UI | Streamlit, one screen, 7 workflows | React + TypeScript dashboard; Streamlit kept as internal admin | Large |
| Business logic | `logic.py` + `store.py`, pandas DataFrames, tuned on 50 SKUs | Reusable service modules, scalable to real store sizes | Medium |
| Inventory ledger | Baseline + post-baseline movements; daily imports **overwrite** rows | Append-only movement ledger, reversals instead of edits | Medium (design change) |
| Workflow/approvals | Owner clicks inside one session; no record of *who* | Draft → pending → approved → executed state machine, audit events | Large |
| AI | None (explicitly "no AI assistant") | Responses API + tool catalogue, usage metering, budgets, evals | New |
| WhatsApp | None | Webhook, account linking, templates, approval links | New |
| Jobs | Everything synchronous in the request | Redis/queue workers for imports, OCR, digests, AI | New |
| Files | Uploaded bytes processed in memory, then dropped | Object storage, retention, tenant-scoped access | New |
| Observability | `st.exception` | Structured logs, error tracking, per-tenant cost/usage | New |
| Currency/timezone | `*_cad` column names; timezone only via an env var in `app.py` | Per-tenant currency and timezone as configuration | Medium |
| Tests | 23 tests on logic/store, no UI/API/security tests | + API, RLS isolation, workflow, AI-eval, webhook tests | Large |

**What carries over almost unchanged:** reorder maths (`logic.analyze`, `next_delivery`), silent-stockout rule, count prioritisation, markdown suggestion, margin guardrail, data-quality score, PO and label PDF generation, the synthetic data generator (useful for demos and load tests), the test suite as a regression net.

---

## 2. The five audit issues in the blueprint — verified against V2

| # | Blueprint claim | Verdict | Evidence |
|---|---|---|---|
| 1 | Sales import validation is weak | **Confirmed.** A day counts as "complete" when the file has `>=` as many *distinct SKUs* as the catalogue has products. It counts unknown SKUs and uses the raw frame, so a file with 40 real + 10 junk SKUs marks the day complete, which then drives silent-stockout alerts. Needs exact set equality against known SKUs. | `store.py:450-455` |
| 2 | PO/invoice reconciliation is weak | **Confirmed.** Posting against a PO adds received units with no cap against `qty_ordered` (over-receipt unflagged), and invoice lines for SKUs not on the PO are silently ignored (`if line:`). | `store.py:578-585` |
| 3 | Expiry lot creation is incomplete | **Confirmed.** Lots are created only at opening import (`:319`) and invoice posting (`:561`). Daily-CSV receipts of dated categories never create a lot, so that stock is invisible to expiry/markdown logic. | `store.py:379-462` (no lot insert) |
| 4 | No cost audit history | **Confirmed.** Cost is overwritten in three places with no history of old value, source or actor. | `store.py:444, 558, 658` |
| 5 | Timezone inconsistency | **Confirmed.** `date.today()` (server-local) is used in `analyze`, `daily_stock`, `seed_demo`, `resolve_staged`; only `app.py` honours `STOCKPILOT_TIMEZONE`. On a cloud server (UTC) every "today" would be wrong for Canadian evenings. | `logic.py:20,76`, `store.py:344,677`, `app.py:69-71` |

## 3. Additional V2 problems the blueprint does not list

| ID | Finding | Why it matters for V3 |
|---|---|---|
| A1 | **Mutable ledger.** `import_daily` does `ON CONFLICT(movement_id) DO UPDATE SET units=…` (`store.py:441`). A posted sale/receipt is silently rewritten. | Contradicts the V3 rule "posted movements are never edited". Replace with *import batches*: re-upload = reverse the prior batch's entries and post new ones, all linked to one idempotency key. |
| A2 | **Scale (now measured).** `analyze()` loops per SKU and re-filters whole DataFrames inside the loop (`recent_cost[recent_cost.sku==sku]`, `_period_totals` per silent candidate). Measured on a replicated synthetic store: 0.16 s at 50 SKUs, 1.4 s at 200, 7.5 s at 500, **42.8 s at 1,000** (~n^2.5; an estimated ~40 min at 5,000 SKUs). A real independent grocer has 5,000–30,000. `load()` also reads every table in full per request (see `spikes/vercel-fastapi/FINDINGS.md`). | Engine must be vectorised (groupby once) and run in a worker, with results persisted as snapshots/recommendations. Needs a load test at ≥10k SKUs. |
| A3 | **Integer-only units.** `_int()` rejects fractions. Produce, deli and bulk items are sold by weight. | Decision D3. Cheap to fix now (NUMERIC(12,3)), expensive after data exists. |
| A4 | **Global destructive onboarding.** `import_store` deletes every table, then reloads. | Must become a tenant-scoped, versioned import; never a global wipe. |
| A5 | **Server-side barcode decoding** via `pyzbar` + system ZBar (`app.py:378`). | Doesn't fit a React/API design. Use browser-side decoding (ZXing / native `BarcodeDetector`) in the dashboard. |
| A6 | **PyMuPDF (`fitz`) is AGPL-licensed** (`requirements.txt`, `documents.py:111`). Offering it inside a network-served closed-source SaaS triggers AGPL obligations unless you buy a commercial licence. | Decision D5: replace with `pdfplumber`/`pypdf`, or license it. Do this before the invoice service is built on it. |
| A7 | **Currency baked into names** (`unit_price_cad`, `unit_cost_cad`, `money()` prints `CA$`). | Rename to neutral columns + per-tenant currency (blueprint requires configurable currency). Do it in the migration, once. |
| A8 | **No supplier performance data is captured.** PO has `delivery_date` but no actual received date, fill rate or invoice-vs-PO variance is stored. | The V3 "Supplier performance" tool and module have nothing to read. Capture the data from day one of the pilot. |

Also worth keeping in mind (not bugs): V2's "forecast" is a 40% 7-day / 60% 28-day blend (`logic.py:103`), not a forecast model. That is fine to launch with (blueprint default), but the `forecasts` table and `explain_forecast` tool need at least a stored baseline forecast plus a **backtest metric (e.g. WAPE)** so "forecast evaluation" means something.

---

## 4. What is missing from the blueprint

**Product / engineering**
1. **Billing & subscriptions.** `tenants.plan` exists but nothing enforces or charges it. For a 2–5 store pilot, invoice manually; plan a Stripe step before general launch.
2. **Transactional email** (verification, password reset, approval fallback) and **MFA** for approvers.
3. **POS/data connectors.** CSV upload every day is the biggest adoption friction. Not for V3 launch, but the ingestion layer should be designed as pluggable (Square, Clover, Lightspeed are the likely first three).
4. **Onboarding flow.** The pilot gate says "new store configured without a developer". That needs a guided import wizard with validation errors a shop owner can act on (V2's reconciliation rules are a good start).
5. **Admin/support console** (impersonation with audit, tenant status, usage, retry failed jobs). Streamlit can serve as this.
6. **CI/CD, infrastructure-as-code, secrets management, environment parity.** Mentioned as environments, not as tasks.
7. **Prompt-injection defence.** Invoice text, supplier names and product names are *untrusted input* flowing into the model. Tool boundary + schema-validated arguments + "no action from document content" tests must be an explicit work item.
8. **Idempotency and concurrency for workflow execution** (double-click on Approve, webhook retries, worker retries).
9. **Data retention, export and deletion** per tenant (offboarding).
10. **Rate limiting and abuse controls** for chat and WhatsApp endpoints.

**Legal / compliance (Canadian market)**
11. **PIPEDA** (and **Quebec Law 25** if any Quebec store is a pilot): privacy policy, consent, breach process, data-residency stance. Strong default: host in a Canadian region.
12. **Subprocessor agreements/terms**: OpenAI, Meta/WhatsApp provider, cloud. Confirm OpenAI data-retention/no-training settings for the API project.
13. **ToS / pilot agreement** stating the product is advisory, not a food-safety or accounting system (V2's README already has good wording to reuse).

**Commercial / ops**
14. **French-language** UI and WhatsApp templates if Quebec is in scope (decision D12).
15. **Pilot success metrics** (e.g. stockouts avoided, hours saved, waste reduced) so the paid-pilot question can be answered.

---

## 5. Points in the blueprint I would change or double-check

1. **Schedule.** Phase 2 (weeks 3–4) packs FastAPI + PostgreSQL + RLS + auth + RBAC + object storage + Docker + backups *with a restore test* into two weeks. That is realistically 4–5 weeks for one person. Invoice OCR + matching in two weeks is also tight. Re-baselined schedule is in section 9.
2. **Model names and prices (GPT-6 Luna / 6.1 Terra / 6.2 Sol, "checked 27 Dec 2026").** I cannot verify these from here, so I'm treating them as unconfirmed. The plan makes model IDs and prices **configuration, not code**, and requires a price check before the Phase 4 build. The token-cost arithmetic in the blueprint is internally correct (I re-computed light/typical/heavy: $0.055 / $0.646 / $4.07).
3. **Currency arithmetic in 5.4.** It converts CA$59 at ₹90, but ₹90 was set as the *USD* rate; CAD is worth noticeably less than USD, so revenue is overstated. At roughly ₹60–65 per CA$ the margin is still high (~85%), but re-check with the current rate.
4. **Per-store cost at pilot scale.** "₹420–₹1,550 per store" is an allocation. With 2–5 stores the real number is the fixed bill for managed Postgres + Redis + containers + monitoring, which will dominate. Budget the fixed environment cost explicitly for the pilot.
5. **Redis + Celery.** Reasonable, but a Postgres-backed job queue removes one managed service and one failure mode at pilot scale (decision D8).
6. **Local OCR vs. quality.** Tesseract on phone photos of supplier invoices is unreliable. The blueprint says "local OCR where practical" and also uses a model for text interpretation. Decide the invoice strategy from real sample invoices (decision D6) before committing a phase to it.
7. **RLS pitfall to plan for.** RLS is bypassed by superusers/table owners. The app must connect as a restricted role and set the tenant per transaction (`SET LOCAL app.tenant_id`), and the isolation tests must run as that role.
8. **WhatsApp lead time.** Meta business verification and template approval take days to weeks and are not on the critical path of code, so start them in week 1, not in Phase 6.
9. **"Execute" autonomy.** Agree. Keep launch at Analyse + Prepare. Also treat *WhatsApp text replies* as never sufficient for approval; only an authenticated link or verified interactive button flow (as the blueprint says).

---

## 6. Decisions (resolved 2026-12-28)

You accepted my recommendation for D2–D11 and D13, chose **Vercel** for D1 and **English only** for D12. The table keeps my original wording; the two overrides are marked. Consequences of the Vercel choice are in section 6A.

| ID | Decision | My recommendation | Needed by |
|---|---|---|---|
| D1 | Cloud provider and region | **OVERRIDDEN → Vercel** for the build and pilot; move to AWS/GCP/Azure once clients onboard (so keep the code portable, see 6A) | Phase 0 |
| D2 | Authentication: managed IdP vs self-built | Managed IdP (MFA, reset, email verification included); self-built only if cost-blocked | Phase 0 |
| D3 | Quantities: integer vs decimal | Decimal `NUMERIC(12,3)` from the start | Phase 1 |
| D4 | Multi-store scope | Schema supports `store_id` + transfers from day 1; UI/transfers for one store per tenant first | Phase 1 |
| D5 | PDF library (AGPL issue) | Replace PyMuPDF with `pdfplumber`/`pypdf`; rasterise for OCR with a permissive tool | Phase 1 |
| D6 | Invoice extraction strategy | CSV + text-PDF first; photos/scans only after testing on 20–30 real invoices | Phase 5 |
| D7 | WhatsApp provider | Evaluate Meta Cloud API direct vs a BSP (Twilio/360dialog); pick on Canadian number support and price | Phase 0 (start verification) |
| D8 | Job queue | Postgres-backed queue first; Redis only if needed | Phase 2 |
| D9 | Currency column naming | Neutral names (`unit_price`, `unit_cost`) + tenant currency | Phase 1 |
| D10 | Billing | Manual invoicing for pilot; Stripe before general launch | Phase 7 |
| D11 | AI model IDs and prices | Config-driven; verify against the official pricing page at Phase 4 start | Phase 4 |
| D12 | Languages | **OVERRIDDEN → English only.** No i18n work. (Quebec pilots are therefore out of scope for now; Law 25 / French requirements would need revisiting before onboarding one.) | Phase 3 |
| D13 | Repo hosting and branching | Git repo inside `SPV3/`, remote on GitHub, trunk-based with PRs and CI | Phase 0 |

---

## 6A. What choosing Vercel changes

Vercel is a good fit for the React dashboard and for short request/response APIs. Several blueprint assumptions (always-on workers, Redis, local OCR binaries, a persistent Streamlit server) do **not** map directly onto a serverless platform. I have **not** verified Vercel's current limits (function duration, bundle size, supported Python runtime, Postgres/storage/queue offerings, regions); the Phase 0 spike (step 0.6) must confirm them before Phase 2 is designed in detail.

| Blueprint assumption | On Vercel | Plan response |
|---|---|---|
| FastAPI backend | Runs as Python serverless functions, short-lived | Keep FastAPI; keep every request short; push heavy work to jobs |
| Long-running workers (Celery/Redis) | No always-on process | D8 (Postgres-backed queue) fits: scheduled/queue-triggered function drains jobs in small chunks. No Redis |
| PostgreSQL + RLS | Provided by a marketplace partner (e.g. Neon, Supabase), not by Vercel itself | Choose the provider in the spike. Serverless needs pooled connections: tenant context must be set per transaction (`SET LOCAL`), which works with transaction-mode pooling |
| Object storage | Vercel Blob (not S3-compatible) | `storage` adapter interface; Blob now, S3-compatible later |
| pandas/numpy engine in a function | Bundle size and cold-start limits | Spike measures it. Fallback: run analysis in the job runner and read persisted snapshots from the API |
| Tesseract OCR / system binaries | Not available in functions | Matches D6: CSV + text-PDF first; photo/scan OCR via an external service later |
| AI tool loop | Bounded by function duration | Cap rounds/time per request (already required in 4.4); stream responses; long analyses become jobs |
| WhatsApp webhook | Fine as a function | Acknowledge fast, enqueue, process asynchronously |
| Streamlit (`legacy_v2`) as admin tool | Not hostable on Vercel | Stays a local/internal tool; the admin console becomes a protected section of the React app (step 7.6) |
| Data residency | Region and database location to be checked | Record the actual regions in the privacy pack (7.5); do not promise Canadian residency until verified |

**Portability rules (so we can move to AWS/GCP/Azure later):**
1. `domain/` and `services/` never import Vercel-specific APIs; all platform access goes through adapters (`storage`, `queue`, `scheduler`, `secrets`).
2. The backend must also run as a plain container (`docker compose up`); this is also the local dev environment.
3. Postgres is standard (no provider-specific features beyond RLS and extensions available on every managed Postgres).
4. Infrastructure choices are recorded as ADRs; moving is a documented runbook, not a rewrite.

**Fallback if the spike fails:** React frontend on Vercel, FastAPI + job runner as a container on a non-AWS/GCP host (e.g. Fly.io / Render / Railway), same Postgres. Still consistent with your instruction not to use AWS or GCP now.

---

## 7. Repository layout (this repository)

```text
SPV3/
  V3_BUILD_PLAN.md          this document
  docs/                     ADRs (decisions), API spec, runbooks, threat model
  legacy_v2/                frozen copy of V2 (kept runnable as internal admin/test tool)
  backend/
    app/
      api/routes/           chat, whatsapp, approvals, inventory, planning, imports, admin
      core/                 config, security, tenant_context, timezone/currency
      domain/               PURE Python (no DB, no web): ledger, replenishment, expiry,
                            margin, quality, calendar  <- extracted from V2 logic.py
      services/             inventory, planning, invoices, suppliers, workflows, notifications
      services/ai/          client, model_router, orchestrator, tools/, prompts/, usage_meter
      repositories/         the only code that touches SQL
      models/ migrations/   SQLAlchemy models, Alembic migrations
      workers/              import, OCR, digest, notification, AI jobs
    tests/                  unit, integration, isolation (RLS), workflow, ai_eval, webhook
  frontend/                 React + TypeScript (Vite)
  infra/                    docker-compose, IaC, CI workflows
  data/synthetic/           regenerated demo/load-test datasets (from V2 generator)
```

Rule: `domain/` has no imports from web, DB or AI code. That is what keeps "the engine owns the numbers" testable and lets the AI layer call it without ever touching SQL.

---

## 8. Step-wise build plan

Each step lists the **deliverable** and how we know it is **done**. Every phase ends in an **exit gate**; we do not start the next phase until it passes. Steps marked ⚑ are on the critical path.

### Phase 0 — Decisions, setup, long-lead items (week 0–1)

| Step | Deliverable | Done when |
|---|---|---|
| 0.1 | Answer D1, D2, D7, D13 (and note the rest) | Written as ADRs in `docs/` |
| 0.2 | `git init` in `SPV3/`, remote repo, branch rules, CI skeleton | A PR runs lint + tests |
| 0.3 | Copy V2 into `legacy_v2/`; run its 23 tests on Python 3.11/3.12 and 3.14 | Baseline: all pass, results recorded |
| 0.4 | Start long-lead items: Meta business verification + WhatsApp number, cloud account/billing alerts, OpenAI org + separate dev/prod projects, domain + DNS | Each has an owner and a status |
| 0.5 | Collect 20–30 real supplier invoices (photos, PDFs, CSVs) and a real store's sales/inventory export if a pilot store will share one | Stored privately (not in git) |
| 0.6 | **Vercel feasibility spike** (throw-away, in `spikes/`): FastAPI function importing pandas + the V2 engine; connect to a marketplace Postgres through a pooler; prove `SET LOCAL` tenant context + an RLS policy; run a scheduled/queued job; store and read a file | Written findings (limits, region, cost, what failed) and a go / fallback decision in an ADR. **Status: conditional go; live checks L1–L5 open** (`spikes/vercel-fastapi/FINDINGS.md`) |

### Phase 1 — Stabilise and extract the V2 engine (weeks 1–4) ⚑

| Step | Deliverable | Done when |
|---|---|---|
| 1.1 | **Ledger redesign ADR**: append-only ledger, import batches with idempotency keys, reversals instead of UPSERT (A1); opening balance as a ledger entry | ADR approved; examples for re-upload, correction, backdated sale |
| 1.2 | Fix audit #1: exact SKU-set validation for "complete sales day" | Regression test: junk-SKU file does not mark day complete |
| 1.3 | Fix audit #2: PO/invoice reconciliation flags over-receipt and unlisted lines | Tests for over-receipt, extra line, short shipment |
| 1.4 | Fix audit #3: lot creation for every receipt path in dated categories | Test: daily-CSV receipt of dairy creates a lot or a blocking prompt |
| 1.5 | Fix audit #4: `cost_history` events (old, new, source, date, actor) | Every cost write path produces an event |
| 1.6 | Fix audit #5: store-aware dates everywhere; ban bare `date.today()` | Test passes under `TZ=UTC` and a Pacific time zone near midnight |
| 1.7 | Apply D3/D9: decimal quantities, neutral currency columns | Existing tests migrated and green |
| 1.8 | Extract `domain/` (pure functions over plain data) from `logic.py`/`store.py`; define repository interfaces | Core calculations run with no Streamlit, no SQLite import |
| 1.9 ⚑ | **Do this first in Phase 1.** Vectorise `analyze()` (and `load()`); benchmark with `spikes/vercel-fastapi/scripts/scale_probe.py` plus a 10k-SKU × 180-day set | 5,000 SKUs analysed in well under the 300 s function limit (target: under 30 s) and 10,000 SKUs run as a job; results identical to the original engine on the 50-SKU set |
| 1.10 | Replace PyMuPDF (D5); move barcode decoding out of the server (A5) | Invoice PDF test still passes; no AGPL dependency remains |

**Exit gate:** original 23 tests (ported) + new regression tests for audit #1–5 and A1/A3 pass; engine usable as a library.

### Phase 2 — SaaS foundation (weeks 4–9) ⚑

| Step | Deliverable | Done when |
|---|---|---|
| 2.1 | Docker Compose dev env: API, Postgres, (queue), MinIO | One command starts everything |
| 2.2 | PostgreSQL schema + Alembic: tenants, stores, users, memberships, products, suppliers, lots, ledger, sales, POs, invoices, forecasts, recommendations, approvals, audit_events, ai_usage | Migrations apply cleanly on empty DB |
| 2.3 | **Tenant isolation:** `tenant_id`/`store_id` on every table, RLS policies, restricted app DB role, per-transaction tenant context | Automated test: tenant A cannot read or write tenant B, run as the app role |
| 2.4 | Authentication (per D2) + RBAC (owner/manager/staff) | Permission matrix tested per endpoint |
| 2.5 | Import service: CSV upload → object storage → idempotent batch → ledger; original file retained | Same file twice = no change; failed file = no partial writes |
| 2.6 | Migrate V2 demo data into Postgres and reconcile | Balances equal V2's for all 50 SKUs |
| 2.7 | Background job runner (per D8) with retry and dead-letter | Failed job is visible and retryable |
| 2.8 | Backups + **tested restore** | Restore into a clean DB verified by reconciliation |
| 2.9 | Staging environment via IaC + CI/CD deploy | Merge to main deploys to staging |
| 2.10 | Structured logging with tenant/request IDs; error tracking | A failure can be traced to tenant + request |

**Exit gate:** two test stores in one environment, provably isolated; backup restored; staging live.

### Phase 3 — API, workflow engine and React dashboard (weeks 9–13) ⚑

| Step | Deliverable | Done when |
|---|---|---|
| 3.1 | Inventory + planning endpoints wrapping the engine; analysis results persisted as snapshots/`recommendations` | API output equals engine output |
| 3.2 | **Workflow state machine**: draft → pending_approval → approved/rejected → executed/failed; policy checks (supplier, pack sizes, minimum order, budget); idempotent execution | Invalid transitions rejected; double-approve executes once |
| 3.3 | `audit_events` with before/after, actor, request ID | Every state change is traceable |
| 3.4 | Dashboard shell: login, store selection, navigation, i18n scaffolding (D12) | Works on desktop and phone widths |
| 3.5 | Screens: data health, stock/categories, replenishment, expiry/markdown, margin, invoices (manual), counts with browser barcode scan | Feature parity with the 7 V2 workflows |
| 3.6 | Approval inbox + audit trail UI + in-app notifications | Authorised user approves a draft PO; audit record visible |
| 3.7 | PO PDF and label PDF generation as API/worker outputs | Same output as V2 |

**Exit gate:** a pilot-capable product **without AI**: an owner can run a store day in the web app, and a draft PO goes through approval with a full audit trail. (This is a useful commercial milestone on its own.)

### Phase 4 — AI foundation and Inventory Analyst (weeks 13–16)

| Step | Deliverable | Done when |
|---|---|---|
| 4.1 | Verify models/prices (D11); central OpenAI client; keys server-side only; model IDs/prices in config | No OpenAI call exists outside `services/ai/` |
| 4.2 | Model router (routine vs complex) | Routing rules unit-tested |
| 4.3 | Read-only tool catalogue: inventory summary, low stock, expiring lots, product performance, replenishment plan, explain_forecast | Tenant/store come from the session, never from model arguments; tools reject out-of-role calls |
| 4.4 | Orchestrator loop: multi-round tool calls, schema validation, max rounds/tokens/time, error and refusal handling | Bounded in every dimension |
| 4.5 | Usage meter + per-tenant budgets with 50/80/100% alerts and a hard cap | Cost per tenant/feature/model visible; cap enforced |
| 4.6 | Conversation store (tenant-scoped, summarised history) | No cross-tenant leakage in tests |
| 4.7 | **Evaluation suite**: question set with expected tool use; checks that every figure in an answer appears in a tool result; prompt-injection cases (hostile product/supplier/invoice text) | Fails the build if invented numbers or injected actions pass |
| 4.8 | Chat UI in the dashboard with source/tool-result drill-down | User can see where each number came from |

**Exit gate:** useful questions answered from live data, every figure traceable, budget cap proven.

### Phase 5 — Business Advisor, Procurement Copilot, Invoice Intelligence (weeks 16–19)

| Step | Deliverable | Done when |
|---|---|---|
| 5.1 | Baseline forecast stored daily + backtest metric (WAPE) per SKU group | `explain_forecast` has real inputs and an accuracy number |
| 5.2 | Daily/weekly summary job (numbers from engine; AI writes the narrative only) | Summary figures equal backend calculations |
| 5.3 | Anomaly rules with measurable triggers; margin-erosion report using cost history | Each alert states its trigger |
| 5.4 | Supplier performance capture (A8): actual vs expected delivery, fill rate, invoice vs PO variance | Metrics computed from pilot data |
| 5.5 | Procurement Copilot: `create_purchase_order_draft` → workflow → approval | Quantities come from the planning engine; AI cannot alter them |
| 5.6 | Invoice pipeline per D6: extract → match to PO/SKU → discrepancy report → **receiving draft** | Uncertain matches go to a human queue; no stock posts before approval |

**Exit gate:** a real invoice is uploaded, matched against a PO, discrepancies shown, and nothing changes stock until a person approves.

### Phase 6 — WhatsApp (weeks 19–21)

| Step | Deliverable | Done when |
|---|---|---|
| 6.1 | Webhook with signature verification and event de-duplication | Forged and replayed requests are rejected |
| 6.2 | Phone ↔ verified-user linking; unlinked numbers get nothing | Test: unlinked number cannot read data |
| 6.3 | Conversational Q&A using the same tools, permissions and budgets as the dashboard | Same question, same answer, same limits |
| 6.4 | Templates, opt-in tracking, 24-hour-window handling; morning/expiry/draft-order/exception/weekly messages | Templates approved by Meta; opt-out honoured |
| 6.5 | Secure approval links: single-use, expiring, re-checks role/status/amount/expiry; step-up auth for sensitive actions | Replayed or expired link cannot execute |
| 6.6 | Retry + dead-letter for message failures | A failed send never loses the underlying action |

**Exit gate:** owner asks a stock question on WhatsApp, gets a grounded answer, and approves a draft PO through the secure flow.

### Phase 7 — Hardening and pilot readiness (weeks 21–23)

| Step | Deliverable | Done when |
|---|---|---|
| 7.1 | Security review: isolation, authz, webhook, upload (type/size/malware), secrets, dependency scan, threat model | Findings fixed or accepted in writing |
| 7.2 | Load test at pilot scale plus a large-catalogue store | Latency/throughput report |
| 7.3 | AI evaluation report on real pilot-style questions | Meets pre-agreed accuracy and safety thresholds |
| 7.4 | Cost controls live; fixed-cost budget for the environment documented | Spend visible per tenant and in total |
| 7.5 | Legal pack: privacy policy, ToS/pilot agreement, subprocessor list, breach runbook (PIPEDA / Law 25) | Reviewed by someone qualified |
| 7.6 | Self-serve onboarding wizard + support/admin console | New store set up without a developer |
| 7.7 | Restore drill and incident runbook | Documented and rehearsed |
| 7.8 | Billing: manual invoicing for pilot; Stripe design for later (D10) | Decision recorded |

**Exit gate:** 2–5 pilot stores can run on it with monitoring, tested backups and a recovery procedure.

### Phase 8 — Pilot and iterate (ongoing)

Onboard 2–5 stores, weekly review of usage, AI cost, stockout/waste outcomes and support load; feed findings into the backlog. Decide on Execute-level autonomy, POS connectors, Stripe and multi-store UI **only after** this evidence.

---

## 9. Schedule

| Phase | Blueprint | Re-baselined (solo dev + AI coding help) |
|---|---|---|
| 0 Setup | — | Weeks 0–1 |
| 1 Stabilise/extract engine | 1–2 | Weeks 1–4 |
| 2 SaaS foundation | 3–4 | Weeks 4–9 |
| 3 API + workflow + React | 5–6 | Weeks 9–13 |
| 4 AI foundation | 7–8 | Weeks 13–16 |
| 5 Advisor / Copilot / Invoices | 9–10 | Weeks 16–19 |
| 6 WhatsApp | 11–12 | Weeks 19–21 |
| 7 Hardening + pilot readiness | 13–14 | Weeks 21–23 |
| **Total** | **14 weeks** | **~20–23 weeks** |

**If you must hit ~14–16 weeks, cut in this order:** (1) photo/scan invoice extraction, keep CSV + text-PDF; (2) WhatsApp approvals, keep Q&A + notifications + links to the dashboard; (3) anomaly detection and supplier-performance analytics; (4) French UI; (5) self-serve onboarding (onboard pilot stores by hand). **Do not cut:** tenant isolation, audit trail, usage budgets, restore test, AI evals.

Phase 3's exit gate is a natural **early-demo / early-pilot point (~week 13) with no AI at all**, which de-risks the whole programme.

---

## 10. Main risks

| Risk | Mitigation |
|---|---|
| Cross-tenant data leak | RLS + restricted DB role + automated isolation tests in CI from step 2.3 |
| AI invents or misquotes numbers | Tools return all figures; eval suite checks every number against tool output; deterministic engine owns calculations |
| Prompt injection via invoices/product text | Schema-validated tool args, no actions derived from document content, dedicated injection tests |
| AI cost runaway | Per-tenant budgets, hard cap, bounded loops, routing to the cheaper model |
| Engine too slow on real catalogues | Phase 1.9 vectorisation + 10k-SKU load set before any API work |
| Ledger semantics wrong | Ledger ADR (1.1) before schema (2.2); reconciliation tests against V2 balances |
| WhatsApp approval delays | Start Meta verification in week 1 |
| Invoice extraction disappoints | Decide from real invoices (0.5, D6); human-review queue is mandatory either way |
| Scope creep (voice, auto-purchasing, custom ML) | Keep the blueprint's "postpone" list; revisit after pilot evidence |
| Solo-developer bus factor | ADRs, runbooks, IaC, CI from the start |

---

## 11. Mapping to the blueprint's first 10 tickets

| Blueprint ticket | Plan step |
|---|---|
| 1 Inspect/document V2 + tests | 0.3 (this analysis already covers the inspection) |
| 2 Extract logic from Streamlit | 1.8 (after the audit fixes 1.2–1.7) |
| 3 FastAPI + health check | 2.1 / 3.1 |
| 4 PostgreSQL schema + migrations | 1.1 → 2.2 |
| 5 Tenant/store/user/membership models | 2.2–2.4 |
| 6 Auth + tenant-scoped DB access | 2.3–2.4 |
| 7 Migrate product/supplier/inventory/sales | 2.5–2.6 |
| 8 Inventory + replenishment endpoints | 3.1 |
| 9 Workflow/approval state machine | 3.2–3.3 |
| 10 OpenAI Responses API + read-only tools | 4.1–4.4 |

New tickets added by this plan: Phase 0 long-lead items, audit-fix batch (1.2–1.6), ledger ADR, scale work (1.9), AGPL replacement (1.10), usage budgets and AI evals (4.5, 4.7), legal pack and onboarding (7.5–7.6).

---

## 12. Next step

Phase 0 progress is tracked in `docs/PHASE0_STATUS.md`. Remaining Phase 0 work is the Vercel spike (0.6), the auth-vendor and Postgres-provider choices that spike informs, and the long-lead accounts (Meta/WhatsApp, OpenAI projects, domain). Phase 1 (engine fixes and extraction) starts after the Phase 0 exit check. The schedule in section 9 stands unless you ask for the cut-list.
