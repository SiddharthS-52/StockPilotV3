# Phase 2 status — SaaS foundation

Last updated: 2026-12-28

| Step | Item | Status |
|---|---|---|
| 2.1 | Local dev environment | **Written, not run here.** `infra/docker-compose.yml` (PostgreSQL 16) and `backend/scripts/dev_db.py`, which is tested against a real server. The machine that wrote this has no Docker; CI uses a Postgres service container |
| 2.2 | PostgreSQL schema + Alembic | **Done.** Three reversible migrations: platform and tenancy, catalogue and ledger, orders/invoices/records (25 tables). Tables for forecasts, recommendations, approvals and AI usage arrive with their own phases |
| 2.3 | Tenant isolation | **Done.** Forced RLS on every tenant table, three non-privileged roles, composite foreign keys, append-only triggers, sign-up functions. 67 database tests discover the tables from the catalogue; 11 mutations caught. ADR 0007 |
| 2.4 | Authentication and RBAC | **Done.** Vendor-neutral OIDC token verification (`app/api/jwt_auth.py`: asymmetric algorithms only, issuer/audience/expiry, JWKS with rotation and refresh limits, the algorithm-confusion and `alg: none` attacks tested); roles owner/manager/staff with an explicit permission matrix (`app/domain/permissions.py`) and backdating limits; FastAPI endpoints for identity, stores, stock balances, barcode scans, audit trail and team management (invitations with single-use hashed tokens, roles, removal, last-owner rule); migration 0004. The matrix is tested against **every endpoint and every role**, discovered from the application. ~170 new tests; 14 deliberate breaks caught. Passwords and sessions are the identity provider's job (decision D2), so none are stored here |
| 2.5 | Import service (upload, object storage, idempotent batch) | **Done.** `POST /imports/sales` and `/imports/receipts` (raw CSV body, size-capped while streaming, optional `Idempotency-Key`), `GET /imports` and `GET /imports/{id}/file`. The pipeline (`app/persistence/import_pipeline.py`) keeps the audited in-memory domain rules: it stores the original first, takes a per-store advisory lock, loads only the slice of ledger/lots/costs/quarantine the file can affect (earlier history is one carried balance), runs the domain code, and writes the difference in ONE transaction. Same file twice: no ledger change (each upload still gets its own batch row); same key: the first result is replayed, a different file under it is a 409; a rejected file writes nothing, is recorded as a `failed` batch and its original stays downloadable. Roles and backdating limits are enforced before anything is stored. Randomised equivalence tests run the Postgres pipeline against the in-memory domain. 33 deliberate breaks of the pipeline, API and storage: 31 caught (the first run missed 7 and each got a test). Two remain by design: remapping `reverses` ids of entries created in the same batch (the domain never reverses its own new rows) and a storage symlink guard whose test needs link privileges (it runs in CI on Linux). Also fixed: `/inventory/balances` returned `1E+1` for a balance of 10. Not yet: a cloud storage adapter (Vercel Blob, step 2.9), counts are not loaded by the pipeline (they arrive with the counts endpoints), `products.unit_cost` is not synced from cost events |
| 2.6 | Migrate V2 demo data into Postgres and reconcile | Not started |
| 2.7 | Background job runner | Not started (pattern proven in the Vercel spike; the `jobs` table exists) |
| 2.8 | Backups and tested restore | Not started |
| 2.9 | Staging environment and CI/CD deploy | Not started (needs the Vercel account) |
| 2.10 | Structured logging and error tracking | Not started |

## Running the database tests

```bash
cd backend
# any PostgreSQL superuser connection; CI sets this to its service container
export TEST_DB_ADMIN_URL=postgresql://postgres:postgres@localhost:5432/postgres
python -m pytest tests/db
```
Without that variable the tests use an embedded server if `pixeltable-pgserver` is installed (`pip install pixeltable-pgserver`), and skip otherwise.
