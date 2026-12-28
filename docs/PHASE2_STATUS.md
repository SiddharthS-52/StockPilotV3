# Phase 2 status — SaaS foundation

Last updated: 2026-12-28

| Step | Item | Status |
|---|---|---|
| 2.1 | Local dev environment | **Written, not run here.** `infra/docker-compose.yml` (PostgreSQL 16) and `backend/scripts/dev_db.py`, which is tested against a real server. The machine that wrote this has no Docker; CI uses a Postgres service container |
| 2.2 | PostgreSQL schema + Alembic | **Done.** Three reversible migrations: platform and tenancy, catalogue and ledger, orders/invoices/records (25 tables). Tables for forecasts, recommendations, approvals and AI usage arrive with their own phases |
| 2.3 | Tenant isolation | **Done.** Forced RLS on every tenant table, three non-privileged roles, composite foreign keys, append-only triggers, sign-up functions. 67 database tests discover the tables from the catalogue; 11 mutations caught. ADR 0007 |
| 2.4 | Authentication and RBAC | **Done.** Vendor-neutral OIDC token verification (`app/api/jwt_auth.py`: asymmetric algorithms only, issuer/audience/expiry, JWKS with rotation and refresh limits, the algorithm-confusion and `alg: none` attacks tested); roles owner/manager/staff with an explicit permission matrix (`app/domain/permissions.py`) and backdating limits; FastAPI endpoints for identity, stores, stock balances, barcode scans, audit trail and team management (invitations with single-use hashed tokens, roles, removal, last-owner rule); migration 0004. The matrix is tested against **every endpoint and every role**, discovered from the application. ~170 new tests; 14 deliberate breaks caught. Passwords and sessions are the identity provider's job (decision D2), so none are stored here |
| 2.5 | Import service (upload, object storage, idempotent batch) | Not started |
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
