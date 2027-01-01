# Phase 3 status — API, workflow engine and dashboard

Last updated: 2027-01-02

Phase 2's exit gate (two isolated stores, a restored backup, staging live) is met except for **staging being live**: the pipeline is built and
tested, and waits for the owner's accounts (`docs/RUNBOOK_DEPLOY.md`). Phase 3 proceeds locally in the meantime.

| Step | Item | Status |
|---|---|---|
| 3.1 | Inventory and planning endpoints on the engine; results kept as snapshots and recommendations | **Done** (below) |
| 3.2 | Workflow state machine (draft, pending approval, approved/rejected, executed/failed) with policy checks | **Done** (below) |
| 3.3 | Audit events with before/after | **Largely done inside 3.2:** every workflow move writes an audit event and a workflow event with actor, role, request id, before and after (edits carry the old and new payload). Remaining: the same for the older write paths (imports, catalogue edits) |
| 3.4 | Dashboard shell | Not started |
| 3.5 | Screens for the seven V2 workflows | Not started |
| 3.6 | Approval inbox, audit trail UI, notifications | Not started |
| 3.7 | PO and label PDFs as API/worker outputs | Not started |

## 3.1 — what exists

* **`POST /analysis/runs`** (managers and owners) analyses the store now, or as it stood at the end of a past day (`as_of`), and keeps the
  engine's complete output as an **immutable snapshot** (`analysis_runs`, `analysis_tables`; migration 0008; append-only even for the owner).
  **The same data is the same snapshot:** a run is identified by a fingerprint of every input frame plus the date, time of day and engine
  version, so asking again with nothing changed returns the existing run (200, `reused`), and new data makes a new one (201).
  Stores above 400 products are queued for the job runner instead (202; `analysis.run` job; asking twice is one job).
* **Reads serve stored snapshots only; nothing is recomputed on a read:** `GET /analysis/runs`, `/analysis/runs/{id|latest}` (headline numbers,
  data-quality score), `/analysis/runs/{id|latest}/tables/{name}` (skus, categories, silent, order_lines, lots, markdowns, margins, counts,
  issues; paged; one object per row).
* **Recommendations** (`recommendations`): each actionable row of the report as one item of advice with a kind (reorder, markdown, price, count,
  silent_check, data_issue), a stable subject key (`supplier:sku`, lot, sku, issue) so step 3.2 can recognise the same advice across runs, a
  priority (critical products first) and the full engine row as payload. `GET /planning/recommendations` (latest run, or any by `run_id`),
  `GET /planning/recommendations/{id}`.
* **`GET /inventory/status`** (every role): stock, cover and status per product from the latest snapshot, most urgent first, filterable;
  never costs, prices or margins.
* **Acceptance proof:** for a migrated V2 store (daily files, invoices, orders, counts, disposals, price changes) every table the API serves
  equals the engine's own output on the same data, exactly, and equals V2's own engine output; so do the headline numbers and the quality score.
* Audited (`analysis.run`), logged with tenant and request, isolated per tenant (another organisation gets 404 for everything).

## Known limits (deliberate, for later)

* Tables are stored as JSON per run. Fine for pilot stores; a 10,000-product store's `skus` table is a few megabytes per request: filter and
  page in SQL (typed tables) when that matters (plan step 1.9's benchmark shows the engine itself takes about 1.4 s at 10,000 products).
* The engine still loads the store's whole history for each run; windowing comes with the scale work.
* Nothing schedules a daily analysis yet; the first is started by a manager (or a cron-queued `analysis.run` job, which exists).
* Old snapshots are kept forever; a retention rule comes with operations.


## 3.2 — what exists

* **A purchase order is a workflow item** (`workflow_items`; migration 0009): `draft -> pending_approval -> approved -> executed`, with `rejected`,
  `cancelled`, `failed` (and `retry`) as the other states. The state machine is a pure domain module (`app/domain/workflow.py`) and the
  database enforces the same table with a trigger (even a superuser cannot skip a step, edit an order once submitted, or delete an item).
* **Drafts**: `POST /workflow/purchase-orders` (or `/from-recommendations`, which turns reorder advice into one draft per supplier and skips advice
  already in an open order). A draft may be incomplete; its policy findings are shown as it is edited (`PATCH`, with the version you saw).
* **Policy checks** (`app/domain/order_policy.py`), run at submission AND again at approval because things change. Blockers: unknown supplier,
  product not sold by that supplier, quantity not whole cases (or pack differs from the mapping), missing cost, duplicate line, below the supplier
  minimum, delivery in the past, over the weekly purchase budget. Warnings: cost differs from the current cost by more than 10%, another order to the
  same supplier is waiting, order above the owner-approval threshold. The owner sets the budget and the threshold (`PUT /workflow/policy`).
* **Approving places the order, once.** `POST /workflow/items/{id}/approve` locks the item, re-checks, and places the order in the same
  transaction; a second approval (or eight at once) returns the same result and places nothing more. A unique index allows one purchase order
  per item. If placing fails, the item is `failed` with the reason, the approval stands, nothing is half-placed, and `retry` tries again.
  A placed order is incoming stock: the next analysis shows it as pending units.
* **Every move is on the record** (`workflow_events`, append-only, and `audit_events`): who, in what role, when, which request, the state before
  and after, the note, and for edits the payload before and after.
* Permissions: managers and owners draft, submit, withdraw, cancel, approve, reject and retry; only the owner sets the policy and approves above the
  threshold; staff see none of it.

Not yet (later steps): markdown labels, price changes and counts as workflow kinds; notifications to approvers (3.6); the PDF of the order (3.7);
a "different person must approve" rule (small stores often have one person; make it a policy option when a pilot store asks).
