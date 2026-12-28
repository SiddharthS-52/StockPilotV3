-- Spike schema: proves tenant isolation (RLS) and a Postgres-backed job queue.
-- Not the production schema (that is Phase 2, step 2.2).

-- gen_random_uuid() is built into PostgreSQL 13+, so no extension is needed.

-- Two least-privilege roles. Neither owns tables, neither is superuser, neither has BYPASSRLS.
-- Passwords are set by spike/setup.py from environment secrets, never in SQL files.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'stockpilot_app') THEN
    CREATE ROLE stockpilot_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'stockpilot_worker') THEN
    CREATE ROLE stockpilot_worker LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
END
$$;

CREATE TABLE IF NOT EXISTS tenants (
  id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name text NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
  id        bigserial PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES tenants(id),
  sku       text NOT NULL,
  qty       numeric(12,3) NOT NULL DEFAULT 0,   -- decision D3: decimal quantities
  UNIQUE (tenant_id, sku)
);

CREATE TABLE IF NOT EXISTS jobs (
  id         bigserial PRIMARY KEY,
  tenant_id  uuid NOT NULL REFERENCES tenants(id),
  kind       text NOT NULL,
  payload    jsonb NOT NULL DEFAULT '{}'::jsonb,
  status     text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','dead')),
  attempts   int  NOT NULL DEFAULT 0,
  run_after  timestamptz NOT NULL DEFAULT now(),
  locked_at  timestamptz,
  last_error text,
  result     jsonb,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS jobs_claim_idx ON jobs (status, run_after);

-- The tenant for the current transaction. Set with set_config(..., is_local => true).
-- Empty or unset means "no tenant", which matches no rows.
CREATE OR REPLACE FUNCTION current_tenant() RETURNS uuid
LANGUAGE sql STABLE AS
$$ SELECT nullif(current_setting('app.tenant_id', true), '')::uuid $$;

ALTER TABLE items ENABLE ROW LEVEL SECURITY;
ALTER TABLE items FORCE ROW LEVEL SECURITY;
ALTER TABLE jobs  ENABLE ROW LEVEL SECURITY;
ALTER TABLE jobs  FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS items_tenant ON items;
CREATE POLICY items_tenant ON items
  USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant());

DROP POLICY IF EXISTS jobs_tenant ON jobs;
CREATE POLICY jobs_tenant ON jobs
  USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant());

-- The worker must see queued jobs of all tenants to claim them; it still only
-- reaches tenant data (items) through the tenant policy above.
DROP POLICY IF EXISTS jobs_worker ON jobs;
CREATE POLICY jobs_worker ON jobs TO stockpilot_worker USING (true) WITH CHECK (true);

GRANT SELECT, INSERT, UPDATE ON items TO stockpilot_app, stockpilot_worker;
GRANT SELECT, INSERT ON jobs TO stockpilot_app;
GRANT SELECT, INSERT, UPDATE ON jobs TO stockpilot_worker;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO stockpilot_app, stockpilot_worker;
-- Deliberately no grant on tenants: the app roles cannot list other tenants.
