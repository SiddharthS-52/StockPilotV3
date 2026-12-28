# Vercel feasibility spike — findings (plan step 0.6)

Date: 2026-12-28. Code: this folder. Status: **conditional GO**. The platform facts were checked against Vercel's documentation and the technical risks were tested locally, but **nothing has been deployed to Vercel yet** (that needs your Vercel login). Section 5 lists what remains.

## 1. Verdict

| Question | Result | Evidence |
|---|---|---|
| Can FastAPI run on Vercel? | Yes, zero-config; Python 3.12 (default), 3.13, 3.14 | Docs (section 2) |
| Does the V2 engine fit in a function? | Size: yes. Speed: **only for small stores, as written** | Measured (sections 3, 4) |
| Does tenant isolation work through a transaction pooler? | Yes in principle: tenant context is transaction-local, so nothing leaks onto a reused connection | 13 passing tests + mutation check (section 3). Real pooler not tested yet |
| Can we run background work without Redis or an always-on worker? | Yes: Postgres job queue drained by a scheduled function | Tests incl. 4 concurrent workers (section 3). Live scheduled run not tested yet |
| File storage | Vercel Blob works but is **not S3-compatible**, so an adapter is mandatory | Docs; local adapter + tests only |
| Canadian data residency | Compute: possible (Montréal region `yul1`). Database: **Neon has no Canadian region** per its docs; Supabase appears to offer `ca-central-1` (not yet confirmed from its region list) | Docs (section 2) |

**Decision: proceed with Vercel.** Phase 1 (engine fixes) does not depend on it and can start now. Phase 2 should wait for the live checks in section 5.

## 2. Platform facts checked against Vercel's documentation

| Topic | What the docs say | Source |
|---|---|---|
| Python bundle size | 500 MB uncompressed; larger "Large Functions" (up to 5 GB) are in beta | [Functions limits](https://vercel.com/docs/functions/limitations), [changelog](https://vercel.com/changelog/python-vercel-functions-bundle-size-limit-increased-to-500mb) |
| Max duration | 300 s default on all plans; up to 800 s on Pro/Enterprise; 1,800 s extended maximum in beta | [Functions limits](https://vercel.com/docs/functions/limitations) |
| FastAPI | Detected from `requirements.txt`/`pyproject.toml`; `app` in `main.py`/`app.py`/`api/index.py`; the whole app is served as one function | [FastAPI on Vercel](https://vercel.com/docs/frameworks/backend/fastapi) |
| Canadian region | Montréal `yul1` (AWS `ca-central-1`) is available for Functions; regions set in `vercel.json`; its own regional pricing, Pro plan | [yul1 changelog](https://vercel.com/changelog/introducing-the-montreal-canada-vercel-region-yul1) |
| Postgres | Vercel Postgres is retired; Postgres comes from Marketplace partners: Neon, Supabase, Prisma Postgres, AWS Aurora | [Marketplace storage](https://vercel.com/docs/marketplace-storage) |
| Cron / schedules | Cron Jobs are now legacy, replaced by Schedules. Cron on Hobby: once per day; Pro: down to once per minute. Cron invocations follow the function's duration limit | [Cron pricing](https://vercel.com/docs/cron-jobs/usage-and-pricing) |
| Queues | Public beta; billed per operation; messages kept 60 s–7 days | [Queues pricing](https://vercel.com/docs/queues/pricing) |
| Blob | Private stores supported; no S3-compatible endpoint | [Vercel Blob](https://vercel.com/docs/vercel-blob) |
| **Hobby plan is non-commercial** | Commercial use (taking payments, paid client work) requires Pro; a no-revenue prototype is a grey area | [Terms](https://vercel.com/legal/terms) |
| Neon regions | AWS US East/West, Frankfurt, London, Singapore, Sydney, São Paulo; **no Canada** in the docs snapshot I saw; region cannot be changed after creation | [Neon regions](https://neon.com/docs/introduction/regions) |
| Supabase pooler | Port 6543 is transaction-mode only; prepared statements must be off; `SET LOCAL`/`set_config(..., true)` are transaction-local | [Supabase connecting guide](https://supabase.com/docs/guides/database/connecting-to-postgres) |

Caveats: several of these features are beta (Queues, Large Functions, extended duration). Limits and prices change, so re-check before Phase 2. Vercel's docs themselves disagree in places (e.g. supported Python versions).

## 3. What was tested locally (22 tests, all pass)

Run with an embedded PostgreSQL (`pixeltable-pgserver`) or any Postgres via `SPIKE_ADMIN_URL` (CI uses a Postgres service container).

**Tenant isolation (8 tests)** — app role is not superuser and has no `BYPASSRLS`; each tenant sees only its rows; no tenant context matches zero rows; cannot insert rows for another tenant; cannot update another tenant's row; context does not leak after the transaction (simulated pooled-connection reuse); app role cannot list tenants; non-UUID tenant ids are rejected.

**Mutation check:** with `ENABLE/FORCE ROW LEVEL SECURITY` removed from the schema, 6 of these tests fail, so the tests do detect a broken isolation setup. The schema was restored afterwards.

**Job queue (5 tests)** — a job runs under its own tenant's context and sees only that tenant's data; 4 concurrent workers process 30 jobs with every job run exactly once (`FOR UPDATE SKIP LOCKED`); failures retry with backoff then go to `dead`; a crashed worker's stale `running` job is reclaimed; a failing handler's writes are rolled back.

**Storage adapter (4 tests), engine in a function (1), API (5)** — tenant-prefixed keys, path-traversal rejected, decimal quantities, cron secret required on `/jobs/drain`.

**Function size:** dependencies for FastAPI + pandas + numpy + psycopg measured **171 MB** unzipped (pandas 72 MB, numpy 35 MB) on Windows wheels, against the 500 MB limit. Linux wheels were not measured.

## 4. Important finding: the V2 engine does not scale

Unmodified V2 `load()` + `analyze()`, on the synthetic store replicated to larger catalogues (`scripts/scale_probe.py`):

| SKUs | import (s) | load (s) | analyze (s) |
|---|---:|---:|---:|
| 50 | 0.28 | 0.05 | 0.16 |
| 200 | 0.93 | 0.17 | 1.35 |
| 500 | 2.44 | 0.41 | 7.46 |
| 1,000 | 5.25 | 0.82 | **42.77** |

`analyze` grows far faster than linearly (about n^2.5 between 500 and 1,000 SKUs). Extrapolating the same curve gives roughly **40 minutes at 5,000 SKUs and hours at 10,000+**. These are estimates from a replicated dataset, not a measurement of a real store, but the direction is clear and matches the per-SKU DataFrame filtering seen in the code (`logic.py`, finding A2).

Consequences:
- A single API request can never run the current engine for a real grocery store (limit: 300 s default, 800 s on Pro).
- Phase 1 step 1.9 (vectorise `analyze`) is **mandatory and should be an early Phase 1 task**, with a 5,000- and 10,000-SKU benchmark as its exit criterion.
- Even once fast, analysis should run as a job and the API should serve stored results.

## 5. Not verified yet (needs a live Vercel deployment and your accounts)

| ID | Check | Why it matters |
|---|---|---|
| L1 | Deploy `spikes/vercel-fastapi` (after `python scripts/vendor_engine.py`); `GET /health`, `/probe/engine` | Cold start, real bundle size on Linux, real function timing |
| L2 | Connect to a Marketplace Postgres through its pooler (transaction mode); run the isolation checks against it | Pooler behaviour with `set_config(..., true)` and with prepared statements off |
| L3 | Confirm `yul1` is usable on your plan and check where the database physically is | Canadian residency claim |
| L4 | Scheduled invocation of `/jobs/drain` with `CRON_SECRET` | Cron/Schedules behaviour and authentication header |
| L5 | A Vercel Blob adapter (not written) | Storage on the real platform |

Also still open from Phase 0: the **authentication vendor** (not evaluated in this spike) and the **Postgres provider** (Neon lacks a Canadian region, so Supabase or another provider with a Canadian region should be evaluated first).

How to run L1–L4 yourself:

```powershell
cd SPV3/spikes/vercel-fastapi
python scripts/vendor_engine.py
npx vercel login
npx vercel link
npx vercel env add DATABASE_URL        # app-role URL (pooler, transaction mode)
npx vercel env add WORKER_DATABASE_URL # worker-role URL
npx vercel env add CRON_SECRET
npx vercel deploy
```

Database setup: run `spike/setup.py:apply_schema(admin_url, app_password, worker_password)` once as the database admin.

## 6. Recommendations

1. **Keep Vercel** for the build; budget for the **Pro plan** before any paying pilot client (Hobby is non-commercial).
2. **Postgres:** evaluate Supabase (used only as plain Postgres, not its auth/API, to keep us portable) before Neon, because of the Canadian-region question. Decide after L2/L3.
3. **Jobs:** keep the Postgres queue (D8). Treat Vercel Queues as an optional later optimisation, since it is beta.
4. **Phase 1:** start now; move step 1.9 (engine performance) to the front.
5. **Do not promise Canadian data residency** to clients until L3 is confirmed.
