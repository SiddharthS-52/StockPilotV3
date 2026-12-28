# ADR 0007 — Tenancy in PostgreSQL, and identity that does not depend on a vendor

- **Status:** accepted (implements plan steps 2.2 and 2.3; identity part guides step 2.4)
- **Date:** 2026-12-28
- **Code:** `backend/migrations/` (schema), `backend/app/persistence/` (connections, tenant context, provisioning, migrations), `backend/tests/db/`.

## 1. Tenancy

**One shared database, isolated by the database itself.** Every table a tenant owns carries `tenant_id`; the catalogue, ledger and everything below a store also carry `store_id` (decision D4).

1. **Row-level security is enabled AND forced on every tenant table**, with one policy: `tenant_id = current_tenant()`. `current_tenant()` reads a setting that the API sets **per transaction** (`set_config(..., is_local => true)`), so it cannot leak onto a pooled connection (proven in the spike and again here). Unset means "no tenant", which matches no rows.
2. **Three roles, none of them privileged.** `stockpilot_owner` owns the objects and runs migrations; `stockpilot_app` is what the API uses; `stockpilot_worker` runs background jobs. None is a superuser or has BYPASSRLS, the app and worker roles own nothing and cannot change the schema. Roles and the database are created by provisioning (`provision.py`, or the managed provider's console), never by a migration.
3. **Composite foreign keys.** Every child references its parent with `(tenant_id, store_id, key)`, so a row cannot point at another tenant's or another store's data even if application code tries.
4. **Append-only where it matters.** `ledger_entries`, `value_events`, `lot_events` and `audit_events` give the app only `SELECT` and `INSERT`, and a trigger refuses `UPDATE`, `DELETE` and `TRUNCATE` for everyone including the owner (ADR 0003). Unique indexes stop two racing uploads, a twice-reversed entry, a twice-posted invoice line and a second opening balance.
5. **Sign-up without a back door.** The app role cannot insert tenants or users. Two `SECURITY DEFINER` functions, `app_provision_user` and `app_create_tenant`, do it atomically (tenant, store, owner membership, audit record) and are executable by the app role only.
6. **Business rules also live in the schema** where they are cheap to state: `CHECK`s for the sign of a movement, case-pack multiples, margins, supplier cut-off format, currency code; one open draft per supplier; one invoice number per supplier.
7. **Proof is discovered, not listed.** The isolation tests read the catalogue: every table with a `tenant_id` must have forced RLS and a tenant policy, must have seed rows in `tests/db/seed.py`, must show only its own tenant's rows, and must refuse a row written for another tenant. A table added without these fails the build. Eleven deliberate breaks of the migrations (dropping FORCE, a table left out of RLS, an open policy, an extra grant, a missing trigger or index, a widened read policy...) each made the tests fail.

**Store-level access** (a manager who may use only some stores) is enforced by the application from `membership_stores`; the database isolates tenants. Row-level security per store can be added later without changing callers.

## 2. Identity and roles (guides step 2.4)

- **The identity provider only says WHO.** The API verifies an OIDC JWT (signature via the provider's JWKS, issuer, audience, expiry) and takes the subject (`sub`). Any standards-compliant provider works, so the vendor (decision D2: managed provider) is a configuration choice, not a code dependency.
- **Authorization lives in our database.** What a user may do comes from `memberships` (role `owner`, `manager` or `staff`) and `membership_stores`, never from claims in the token. First sign-in provisions the user through `app_provision_user`.
- **Choosing a tenant.** After authentication the API reads the user's memberships (`user_tx`, which exposes only their own), picks the tenant, and runs everything else inside `tenant_tx(tenant, user)`.
- The permission matrix (who may reverse an entry, approve an order, change a price...) is code with a test per endpoint (step 2.4), following ADR 0003 Q2/Q3.

### How step 2.4 implements this

- `jwt_auth.py` accepts a token only if: it names an allowed ASYMMETRIC algorithm (so `alg: none` and HS256-with-the-public-key fail), it carries a key id that the provider publishes (keys inside a token are never used), the signature, issuer and audience match, it is not expired (30 s leeway) or not yet valid, and it has a subject. Keys come from the provider's JWKS endpoint, cached; an unknown key id triggers at most one refresh per 30 s, so garbage cannot make us hammer the provider; an unreachable provider is a 503, not a 401.
- `deps.py` resolves, in order: token (401) -> user provisioned -> organisation chosen among the user's OWN memberships (the `X-Tenant-Id` header is a choice, never trusted: 400/403) -> store chosen among those the membership may use (403) -> role checked against the permission the endpoint declared (403). A user with no organisation is refused everywhere.
- The role is read from the database on every request, so a demotion applies at once. Tokens carry identity only.
- **Invitations.** An owner invites by email; the response shows a random 256-bit token once and only its SHA-256 is stored. Accepting needs a signed-in user whose VERIFIED email equals the invitation's, within 7 days, once. Accepting runs in the inviting organisation's context only after the token's hash matched, so no cross-tenant lookup exists. An organisation always keeps at least one owner.
- Every endpoint declares exactly one permission (or is public, or needs only a signed-in user). `tests/api/test_permission_matrix.py` discovers the routes, compares them with a written matrix and exercises every role against every endpoint, plus no token, bad token, expired token and a user with no organisation.
- Sessions: there are none. Each request carries a bearer token, so there is no session cookie to steal or forge and no CSRF surface; responses are `no-store` and carry a request id that also lands in the audit trail.
- Not in this step: rate limiting and login throttling (the identity provider owns login), CORS (when the dashboard exists), and publishing an OpenAPI schema (disabled until we choose to).

## 3. Choices left open on purpose

- **Auth vendor.** Not needed to write or test any of the above. Criteria when choosing: standard OIDC with MFA and step-up for approvers, acceptable pricing at pilot scale, documented data location.
- **Postgres provider.** Must allow creating the three roles and a database, support row-level security (any real PostgreSQL), and work behind a transaction-mode pooler (the tenant context is transaction-local, so it does). A Canadian region is preferred; Supabase used only as plain Postgres is the first candidate (see `spikes/vercel-fastapi/FINDINGS.md`). Not yet verified live.
- **Tables for later phases** (forecasts, recommendations, approvals, AI usage and conversations) are added by their own migrations in Phases 3-5 and must follow the same rules; the guard tests will insist on it.

## 4. Consequences

- Migrations are a deploy step run as the owner role; the API never runs DDL.
- `psycopg` is LGPL-3.0, used unmodified as a library, which the licence allows for a network service; the licence gate accepts LGPL and still rejects AGPL/GPL.
- The Postgres repositories (steps 2.5-2.6) implement the ports from ADR 0006 on top of this schema and must pass the same contract tests.
