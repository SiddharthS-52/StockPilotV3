# ADR 0003 — Append-only inventory ledger, import batches and corrections

- **Status:** accepted on 2026-12-28 (plan step 1.1). Decisions Q1–Q5 in section 8 were approved as recommended.
- **Date:** 2026-12-28
- **Reference model:** `backend/app/domain/ledger.py`, with 19 tests in `backend/tests/test_ledger_model.py` that execute every example below and compare behaviour with V2.

## 1. Context: how V2 behaves today

V2 derives stock as `baseline + post-baseline movements` (`stockpilot/store.py:363-371`), which is a good foundation. The problems are in how movements change:

| V2 behaviour | Where | Problem for V3 |
|---|---|---|
| Daily imports **overwrite** the existing movement: `ON CONFLICT(movement_id) DO UPDATE SET units=…` | `store.py:440-442` | A posted sale or receipt is silently rewritten. The earlier value, who changed it and why are lost. Breaks the V3 rule "posted movements are never edited" |
| A re-upload only replaces rows **present** in the new file | same | A SKU left out of the corrected file keeps its old sale |
| A physical count compares the count with the total of **all** movements, including later-dated ones | `store.py:637` | A count taken for an earlier day is compared with the wrong expected stock |
| Backdated imports can change stock the owner already counted | README note | Nothing flags the count as out of date |
| Invoice receipts, disposals and counts cannot be undone | none | A wrong receipt can only be "fixed" by another manual adjustment |
| Pre-baseline history is stored in the same table and ignored by a date filter | `store.py:304-317`, `logic.py` | Easy to count by mistake; the rule is implicit |
| Integer units, no record of who did what | `_int()` | Not enough for audit or fractional (weighed) items |

What V2 gets right and V3 keeps: stock is **derived**, never stored as an editable number; a post that would make stock negative on any day is rejected and nothing is saved; imports are atomic.

## 2. Decision

1. **One append-only ledger per store** is the source of truth for stock. Rows are only ever inserted. There is no update and no delete.
2. **Corrections are new rows.** A correction is a *reversing entry* (same SKU, day and kind, opposite quantity, pointing at the row it cancels) followed, if needed, by a new entry. The original is never touched.
3. **Stock is derived**: `stock(product, day) = sum of stock-affecting entries dated on or before that day`. A cached balance table speeds reads and is reconciled against the ledger every night.
4. **The opening balance is a ledger entry**, replacing V2's separate `baseline` table. Pre-opening history is kept for demand analysis but flagged `affects_stock = false`.
5. **Imports are batches.** Each upload creates an `import_batch`; entries point at their batch. Re-uploading is compared **per scope** (store, SKU, business day, kind): identical → nothing happens; different → reverse the live entry and post the next revision.
6. **Business date vs recorded time.** Every entry has `occurred_on` (business date in the store's timezone) and `recorded_at` (when we learned it). This gives "what did we believe on Tuesday?" for free.
7. **Day granularity.** Order inside one business day is unknowable from daily files, so the non-negative rule is checked on end-of-day totals, exactly as V2 does.
8. **Counts are as of their day.** Expected stock is the balance on the counted day. A later-recorded entry dated on or before a count flags that count for review; nothing is auto-edited.

## 3. Data model (sketch for Phase 2; exact DDL belongs to step 2.2)

```sql
CREATE TABLE import_batches (
  id              uuid PRIMARY KEY,
  tenant_id       uuid NOT NULL, store_id uuid NOT NULL,
  source_type     text NOT NULL,                 -- pos_daily | receipts_csv | invoice | history
  file_id         uuid,                          -- original upload in object storage
  file_sha256     text,
  idempotency_key text NOT NULL,                 -- retry of the same request returns the same result
  status          text NOT NULL CHECK (status IN ('posted','failed','reverted')),
  summary         jsonb NOT NULL DEFAULT '{}',   -- created / reversed / unchanged counts
  created_by      uuid NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, store_id, idempotency_key)
);

CREATE TABLE ledger_entries (
  id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id          uuid NOT NULL, store_id uuid NOT NULL, product_id uuid NOT NULL,
  occurred_on        date NOT NULL,              -- business date in the store's timezone
  recorded_at        timestamptz NOT NULL DEFAULT now(),
  kind               text NOT NULL CHECK (kind IN
                       ('opening','sale','receipt','adjustment','waste','donation','surplus_sale')),
  quantity_delta     numeric(12,3) NOT NULL,     -- signed effect on stock (decision D3)
  unit_price         numeric(12,4), unit_cost numeric(12,4),
  affects_stock      boolean NOT NULL DEFAULT true,
  source_type        text NOT NULL,              -- opening | history_import | daily_import | invoice |
                                                 -- count | disposition | reversal | manual
  source_ref         text,                       -- invoice line, count id, ...
  batch_id           uuid REFERENCES import_batches(id),
  scope_key          text,                       -- e.g. daily_import:2026-10-23:MILK:sale
  revision           int  NOT NULL DEFAULT 1,
  reverses_entry_id  bigint REFERENCES ledger_entries(id),
  lot_id             uuid,                       -- step 1.4
  note               text NOT NULL DEFAULT '',
  created_by         uuid NOT NULL,
  CHECK (reverses_entry_id IS NOT NULL OR kind IN ('opening','adjustment')
         OR (kind IN ('sale','waste','donation','surplus_sale') AND quantity_delta <= 0)
         OR (kind = 'receipt' AND quantity_delta >= 0)),
  UNIQUE (reverses_entry_id)                     -- an entry can be reversed at most once
);
CREATE UNIQUE INDEX ledger_scope_revision ON ledger_entries (tenant_id, store_id, scope_key, revision)
  WHERE reverses_entry_id IS NULL AND scope_key IS NOT NULL;   -- two racing uploads cannot both post
CREATE UNIQUE INDEX ledger_one_opening ON ledger_entries (tenant_id, store_id, product_id)
  WHERE kind = 'opening';
CREATE INDEX ledger_read ON ledger_entries (tenant_id, store_id, product_id, occurred_on);
```

**Enforcing "append-only" in the database, not just in the app:** the application roles get `INSERT` and `SELECT` only; a trigger on `UPDATE`/`DELETE`/`TRUNCATE` raises an error for every role except the migration role; RLS (Phase 2.3) scopes every row to its tenant.

**Posting protocol (one transaction per upload):** lock the affected `(store, product)` pairs in sorted order (advisory locks) → compute reversals and new revisions → insert → re-check the non-negative rule from the earliest affected day forward (a window sum per product) → update the balance cache → commit. If any check fails, nothing is written.

**Scale:** daily imports are stored as one entry per store × SKU × day × kind (not per POS line), which bounds the ledger at roughly one row per SKU per day. Per-transaction POS lines, if a connector supplies them, belong in the `sales` fact table and are aggregated into the ledger when posted.

## 4. Worked examples

All executed by `backend/tests/test_ledger_model.py`. Opening balance on 22 Oct: MILK 20, EGGS 5.

### Example 1 — re-upload of the same file
Upload 1 (23 Oct: MILK 4 @ 5.49, EGGS 2 @ 5.99) posts two sale entries. The owner uploads the identical file again by mistake: every scope matches, so **no rows are written** (`unchanged: 2`). MILK stays 16.

### Example 2 — the POS export was wrong (correction)
Upload 1 says MILK sold 4; the corrected export says 6.

| # | sku | day | kind | delta | revision | source | reverses |
|---|---|---|---|---:|---:|---|---|
| 1 | MILK | 23 Oct | sale | -4 | 1 | daily_import | |
| 2 | MILK | 23 Oct | sale | +4 | 1 | **reversal** (batch 2) | #1 |
| 3 | MILK | 23 Oct | sale | -6 | 2 | daily_import (batch 2) | |

MILK is now 14. As of the first upload it was 16 (`known_at` query), so the change is fully explainable. A price-only correction produces the same reversal + new revision (stock unchanged, price history kept). Re-uploading with quantity 0 reverses the sale and posts nothing new.

### Example 3 — backdated receipt after a count
Sales: MILK 4 on 23 Oct, 3 on 24 Oct (stock 13 at end of 24 Oct). The owner counts 12 on 24 Oct → an adjustment of -1. Two days later an invoice for a delivery of 6 dated **23 Oct** is entered.

- The receipt is accepted (it is on or after the opening date and no day goes negative).
- Stock on 24 Oct becomes 18, so the earlier count (expected 13) is **flagged "needs review"**. The owner decides whether to recount. Nothing is changed automatically.
- Had the backdated entry made any later day negative (for example a sale on 23 Oct that leaves 24 Oct at -1), the whole post is **rejected** and nothing is saved.
- An entry dated before the opening balance is rejected.

### Example 4 — full-store file (decision Q1, clarified in step 1.2)
A *partial* file only touches the SKUs it lists (V2 behaviour). A file the uploader **declares to be the whole store for those days** treats every SKU it does not list as sold zero, so an earlier EGGS sale that the corrected file omits is reversed. The declaration is explicit (`full_store_declared`), because the alternative, inferring it, is what V2 got wrong.

*Clarification added 2026-12-28 while implementing step 1.2:* Q1 as originally worded ("a complete-day file treats omitted SKUs as zero") was contradictory, because a file that lists every catalogue SKU omits none. The approved intent is kept and made precise: a day is *complete* either when the file lists every catalogue SKU including zero-sales rows (`listed_only`, the default, V2's intent made exact), or when the uploader declares the file covers the whole store (`full_store_declared`, omitted SKUs = zero). An unfinished day is never complete. Rules and tests: `backend/app/domain/sales_import.py`, `backend/tests/test_sales_import.py`.

## 5. What changes from V2 and what does not

| | V2 | V3 |
|---|---|---|
| Re-upload of a day | Overwrites rows present in the file | Compared per scope; unchanged = no-op, changed = reverse + next revision |
| SKU missing from a corrected file declared full-store | Old row stays | Treated as zero (Q1); a partial file still leaves unlisted SKUs alone |
| Count expected stock | All movements, any date | Balance on the counted day |
| Backdated entry vs earlier counts | Warning in a README | Count flagged for review |
| Undo a receipt, disposal or count | Not possible | Reversing entry (permissions in Q2) |
| Opening balance | Separate `baseline` table | A ledger entry; history flagged `affects_stock = false` |
| Units | Integers | `numeric(12,3)` (D3) |
| Audit | None | `created_by`, `recorded_at`, batch, revision, reversal link |
| Stock derived, never stored as editable | Yes | **Unchanged** |
| Non-negative on every day, all-or-nothing posts | Yes | **Unchanged** (tested against V2: same files accepted and rejected) |

**Evidence that behaviour is preserved:** `test_matches_v2_daily_import_behaviour_over_random_reuploads` runs 25 random partial daily files (sales and receipts, with re-uploads and changes) against both V2's `import_daily` and the ledger model for three random seeds. After every step both accept or reject the same file and both give identical stock for all 50 SKUs. Deliberately breaking the model (no reversal on replace, no negative-stock check, count not as-of) makes the tests fail.

## 6. Migration from V2 (step 2.6)

| V2 | V3 ledger |
|---|---|
| `baseline` row per SKU | `opening` entry on the baseline date |
| `movements` with `source = historical-*` | entries with `affects_stock = false`, `source_type = history_import` |
| `daily-csv` movements | `daily_import` entries, revision 1, batch "migrated from V2" |
| `invoice` movements | `invoice` entries with the invoice line as `source_ref` |
| `count:` adjustments, `verified-disposition`, `resolved-pos` | `count`, `disposition`, `daily_import` entries |
| `staged_issues` | remain in staging; never enter the ledger until resolved |

V2 already overwrote earlier values, so migrated rows start at revision 1 with no correction history. Acceptance: ledger balances equal V2's `balances()` for every SKU.

## 7. Integrity checks (nightly job, plus on demand)

1. Cached balance equals the ledger sum for every product.
2. No product is negative on any business day.
3. Every reversal points at exactly one non-reversal entry of the same SKU, day and kind; no entry is reversed twice.
4. Every import batch's live entries equal the quantities in its stored file.
5. No ledger row changed: compare against a rolling hash chain or the append-only trigger's audit counter.
6. Counts flagged for review are visible to the owner.

## 8. Decisions (all approved as recommended, 2026-12-28)

| ID | Question | Decision |
|---|---|---|
| Q1 | Should a **full-store** POS file treat SKUs it omits as zero (cancelling an earlier sale)? This changes V2 behaviour. *(Refined in step 1.2: the file must be exact-listed or explicitly declared full-store, see Example 4.)* | **Yes** |
| Q2 | Who may reverse an entry? | Owner and manager; staff cannot. Reversing something older than 7 days, or above a value tolerance, goes through the approval workflow (blueprint: "adjusting inventory outside tolerance needs approval") |
| Q3 | How far back may entries be backdated? | Owner: to the opening date. Manager: 30 days. Staff: today and yesterday. All configurable per tenant |
| Q4 | Period close (a "locked through" date after month-end)? | Defer. Reserve a nullable `closed_through` column on stores; no behaviour yet |
| Q5 | Store one ledger entry per SKU per day per kind (not per POS line)? | **Yes**, as in section 3 |

## 9. Alternatives considered

1. **Keep V2's mutable movements and add an audit log.** Rejected: the audit table can drift from the data, and past states cannot be reproduced exactly.
2. **Full event sourcing (every change an event, state rebuilt from events everywhere).** Rejected as heavier than needed; the ledger already gives the audit and replay we want for stock, and other tables can stay conventional with `audit_events`.
3. **Delta-only corrections (one adjustment row for the difference).** Rejected: price and cost corrections would not be visible, and one scope could not be traced to its latest revision.
4. **Bitemporal tables.** We get the useful part (business date plus recorded time) without general bitemporal machinery.

## 10. Consequences and follow-ups

- Step 1.2 (exact SKU-set validation) is what makes complete-day detection safe, so Q1 depends on it.
- Step 1.3 uses reversals for receiving corrections; 1.4 links receipts to lots through `lot_id`; 1.5 records cost changes as events (receipt entries keep a cost snapshot); 1.6 defines how `occurred_on` is derived from the store timezone; 1.7 applies decimal quantities and neutral currency names to this table.
- Phase 2: the schema above is the starting point for step 2.2; the import service (2.5) implements the posting protocol; analytics read effective entries (live, not reversed) through a view.
- The reference model is deliberately in-memory. If you change a decision above, the model and its tests change first, then the schema.
