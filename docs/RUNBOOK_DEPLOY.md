# Runbook: staging deployment

Status: the pipeline, the function, the configuration contract and the checks are built and tested (plan step 2.9).
**Nothing has been deployed yet:** it needs accounts and choices only the owner can make (section 1). Until then the
`deploy-staging` workflow reports "not configured" and stops; it does not fail the build.

## The shape

```
merge to main -> backend-tests pass -> deploy-staging:
   pull the staging project's settings (vercel pull)  ->  check them (scripts/check_env.py)
   -> migrate the database (scripts/migrate_db.py)    ->  build and deploy (vercel deploy --prebuilt --prod)
   -> smoke test GET /health and GET /ready
```

* **Staging is its own Vercel project**, deployed with `--prod`: Vercel runs cron jobs only on a project's production
  deployment, and the job queue (`/internal/jobs/drain`, every 5 minutes) must run in staging too.
* **Do not set a Root Directory** on that project: the pipeline deploys from the `backend` folder.
* The function is `backend/api/index.py`; `backend/vercel.json` sends every path to it. Dependencies come from
  `backend/requirements.txt` (a test keeps it identical to `pyproject.toml`).
* Migrations run BEFORE the new code goes live, so every migration must be additive (add columns and tables, never drop or
  rename in the same release); the old code keeps serving until the deploy finishes.
* `/ready` is false when the database does not answer, when its schema is not the one this code expects, or when storage is not
  configured, so a deploy that would break is caught by the smoke test, not by a customer.

## 1. What the owner provides (once)

| Need | Choice / action | Decision record |
|---|---|---|
| Vercel account, **Pro** plan for anything with paying users (Hobby is non-commercial) | Create a team and a project `stockpilot-staging` | D1, ADR 0002 |
| PostgreSQL | A managed provider with a Canadian region (Supabase as plain Postgres is the first candidate; Neon has none). Region and residency claims wait for check L3 | open |
| Identity provider (D2) | Any OIDC provider with a JWKS URL. Create an API audience `stockpilot-api` | open |
| S3-compatible bucket | Cloudflare R2, Supabase Storage, Backblaze B2, MinIO or S3. Private, versioning on, a key limited to the bucket | new |

## 2. Database (a database administrator, once per environment)

1. Create the roles and the database: `provision_roles`, `create_database` (and `provision_backup_role`, see RUNBOOK_BACKUP_RESTORE).
2. Note three connection strings: the owner (direct, for migrations), the app role and the worker role (through the pooler, transaction mode).
3. First schema: `DATABASE_OWNER_URL=... python backend/scripts/migrate_db.py`.

## 3. Vercel project (from `infra/staging/env.manifest.json`)

Add every `runtime` variable to the project's **Production** environment (`vercel env add NAME production`): `APP_ENV=staging`,
`DATABASE_URL`, `WORKER_DATABASE_URL`, `AUTH_*`, `CRON_SECRET` (16+ random characters), `STORAGE_BACKEND=s3`, `S3_*`.
The function refuses to start with anything missing or unsafe and says which setting, in the function logs.

## 4. GitHub

Create the environment `staging` (add required reviewers if wanted) with the `pipeline` secrets from the manifest:
`VERCEL_TOKEN`, `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID`, `STAGING_DATABASE_OWNER_URL` (and `VERCEL_AUTOMATION_BYPASS_SECRET` if
deployment protection is on). Then run the workflow once by hand (Actions > deploy-staging > Run workflow).

## 5. Live checks this unlocks (from the Phase 0 spike)

| | Check |
|---|---|
| L1 | First deploy: cold start and bundle size of the function; `/health` and `/ready` answer |
| L2 | The app role through the provider's pooler: tenant isolation tests against it |
| L3 | Where the database physically is; only then any data-residency claim |
| L4 | The 5-minute cron reaches `/internal/jobs/drain` with the bearer secret (check the job queue drains) |
| L5 | An upload lands in the bucket (`S3Storage` is tested against the AWS signature examples and a fake server, not yet a real one) |

Vercel now calls cron jobs "Schedules"; `crons` in `vercel.json` still works. If a deployment runs the drain twice per interval, remove one of the two.

## 6. The dashboard (`web/`)

A second Vercel project (root directory `web`, framework Vite) per environment; `web/vercel.json` carries the security headers and the
single-page rewrite. Its build needs `VITE_API_BASE_URL` (the API project's address), `VITE_AUTH_ISSUER`, `VITE_AUTH_CLIENT_ID` and
`VITE_AUTH_AUDIENCE`: the build **fails** without them (no silent defaults outside development) and writes a content-security policy for exactly those
addresses into the page. Then add the dashboard's own address to the API project's `CORS_ALLOWED_ORIGINS` and redeploy the API. In the identity
provider register the dashboard as a public (no secret) client with the redirect address `https://<dashboard>/auth/callback`, the post-logout
address `https://<dashboard>/`, and refresh tokens enabled. The automated deployment of the dashboard joins the pipeline when staging exists.

## Rolling back

Redeploy the previous deployment from the Vercel dashboard (instant). The database does not roll back: additive migrations make the
previous code work against the newer schema. If a migration must be undone, restore from backup (RUNBOOK_BACKUP_RESTORE).
