-- 0001: platform tables, tenant context, tenant bootstrap functions.
-- Runs as `stockpilot_owner` (owns every object). The login roles `stockpilot_app` and
-- `stockpilot_worker` are created by infrastructure provisioning (scripts/provision_db.py), never here.

-- ---------------------------------------------------------------- context
-- The tenant and user of the CURRENT TRANSACTION. Set with set_config(..., is_local => true) so they
-- can never leak onto a pooled connection. Unset or empty matches no rows.
CREATE FUNCTION current_tenant() RETURNS uuid LANGUAGE sql STABLE AS
$$ SELECT nullif(current_setting('app.tenant_id', true), '')::uuid $$;

CREATE FUNCTION current_app_user() RETURNS uuid LANGUAGE sql STABLE AS
$$ SELECT nullif(current_setting('app.user_id', true), '')::uuid $$;

CREATE FUNCTION forbid_mutation() RETURNS trigger LANGUAGE plpgsql AS
$$
BEGIN
  RAISE EXCEPTION '% on % is not allowed: this table is append-only; post a correcting entry instead',
    TG_OP, TG_TABLE_NAME USING ERRCODE = 'integrity_constraint_violation';
END
$$;

-- ---------------------------------------------------------------- tenants, stores, users, memberships
CREATE TABLE tenants (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name       text NOT NULL CHECK (length(btrim(name)) > 0),
  plan       text NOT NULL DEFAULT 'pilot',
  status     text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended', 'closed')),
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE stores (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     uuid NOT NULL REFERENCES tenants (id),
  name          text NOT NULL CHECK (length(btrim(name)) > 0),
  timezone      text NOT NULL CHECK (length(btrim(timezone)) > 0),      -- IANA name; validated by the domain
  currency      char(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
  day_starts_at time NOT NULL DEFAULT '00:00' CHECK (day_starts_at < '12:00'),
  status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'closed')),
  created_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, id)                                                -- target of composite foreign keys
);

CREATE TABLE users (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_subject text NOT NULL UNIQUE,                                -- the identity provider's `sub`
  email            text,
  display_name     text,
  created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE memberships (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id  uuid NOT NULL REFERENCES tenants (id),
  user_id    uuid NOT NULL REFERENCES users (id),
  role       text NOT NULL CHECK (role IN ('owner', 'manager', 'staff')),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, user_id),
  UNIQUE (tenant_id, id)
);

-- Which stores a membership may use. An owner's rows are created for every store.
CREATE TABLE membership_stores (
  tenant_id     uuid NOT NULL,
  membership_id uuid NOT NULL,
  store_id      uuid NOT NULL,
  PRIMARY KEY (membership_id, store_id),
  FOREIGN KEY (tenant_id, membership_id) REFERENCES memberships (tenant_id, id),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);

-- ---------------------------------------------------------------- audit, idempotency, jobs
CREATE TABLE audit_events (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id     uuid NOT NULL REFERENCES tenants (id),
  store_id      uuid,
  actor_user_id uuid,
  action        text NOT NULL,
  entity_type   text NOT NULL,
  entity_id     text,
  before_json   jsonb,
  after_json    jsonb,
  request_id    text,
  occurred_at   timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);
CREATE INDEX audit_events_lookup ON audit_events (tenant_id, occurred_at DESC);

CREATE TABLE idempotency_keys (
  tenant_id    uuid NOT NULL REFERENCES tenants (id),
  key          text NOT NULL,
  request_hash text NOT NULL,
  response     jsonb,
  created_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, key)
);

CREATE TABLE jobs (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id  uuid NOT NULL REFERENCES tenants (id),
  store_id   uuid,
  kind       text NOT NULL,
  payload    jsonb NOT NULL DEFAULT '{}'::jsonb,
  status     text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'dead')),
  attempts   int NOT NULL DEFAULT 0,
  run_after  timestamptz NOT NULL DEFAULT now(),
  locked_at  timestamptz,
  last_error text,
  result     jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);
CREATE INDEX jobs_claim ON jobs (status, run_after);

-- ---------------------------------------------------------------- tenant bootstrap (SECURITY DEFINER)
-- Signing up must create rows no tenant can create for itself, so it goes through these two functions.
-- They run with the owner's rights, set the tenant context themselves, and are the ONLY way to
-- create a tenant or a user. `users` and `tenants` are readable but not writable by the app role.

CREATE FUNCTION app_provision_user(p_subject text, p_email text, p_name text) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS
$$
DECLARE v_id uuid;
BEGIN
  IF p_subject IS NULL OR length(btrim(p_subject)) = 0 THEN
    RAISE EXCEPTION 'an identity subject is required';
  END IF;
  INSERT INTO users (external_subject, email, display_name) VALUES (p_subject, p_email, p_name)
  ON CONFLICT (external_subject) DO UPDATE
    SET email = COALESCE(EXCLUDED.email, users.email), display_name = COALESCE(EXCLUDED.display_name, users.display_name)
  RETURNING id INTO v_id;
  RETURN v_id;
END
$$;

CREATE FUNCTION app_create_tenant(p_owner uuid, p_tenant_name text, p_store_name text, p_timezone text,
                                  p_currency text, p_day_starts_at time DEFAULT '00:00') RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS
$$
DECLARE
  v_tenant uuid := gen_random_uuid();
  v_store uuid := gen_random_uuid();
  v_member uuid := gen_random_uuid();
BEGIN
  IF NOT EXISTS (SELECT 1 FROM users WHERE id = p_owner) THEN
    RAISE EXCEPTION 'unknown owner user';
  END IF;
  PERFORM set_config('app.tenant_id', v_tenant::text, true);
  INSERT INTO tenants (id, name) VALUES (v_tenant, p_tenant_name);
  INSERT INTO stores (id, tenant_id, name, timezone, currency, day_starts_at)
    VALUES (v_store, v_tenant, p_store_name, p_timezone, upper(p_currency), p_day_starts_at);
  INSERT INTO memberships (id, tenant_id, user_id, role) VALUES (v_member, v_tenant, p_owner, 'owner');
  INSERT INTO membership_stores (tenant_id, membership_id, store_id) VALUES (v_tenant, v_member, v_store);
  INSERT INTO audit_events (tenant_id, store_id, actor_user_id, action, entity_type, entity_id, after_json)
    VALUES (v_tenant, v_store, p_owner, 'tenant.created', 'tenant', v_tenant::text,
            jsonb_build_object('name', p_tenant_name, 'store', p_store_name));
  PERFORM set_config('app.tenant_id', '', true);
  RETURN v_tenant;
END
$$;

REVOKE ALL ON FUNCTION app_provision_user(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION app_create_tenant(uuid, text, text, text, text, time) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_provision_user(text, text, text) TO stockpilot_app;
GRANT EXECUTE ON FUNCTION app_create_tenant(uuid, text, text, text, text, time) TO stockpilot_app;
GRANT EXECUTE ON FUNCTION current_tenant(), current_app_user() TO stockpilot_app, stockpilot_worker;

-- ---------------------------------------------------------------- row-level security
-- `users` and `tenants` have no tenant column. They are not FORCEd (so the owner's SECURITY DEFINER
-- functions can write them) and the app role only gets SELECT.
ALTER TABLE users   ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
CREATE POLICY users_self    ON users   FOR SELECT USING (id = current_app_user());
CREATE POLICY tenants_own   ON tenants FOR SELECT USING (id = current_tenant());

-- Every table with a tenant_id: RLS enabled AND forced, one policy on the tenant of the transaction.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['stores', 'membership_stores', 'audit_events', 'idempotency_keys', 'jobs'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_tenant()) '
                   'WITH CHECK (tenant_id = current_tenant())', t);
  END LOOP;
END
$$;

ALTER TABLE memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE memberships FORCE ROW LEVEL SECURITY;
-- A signed-in user may read THEIR memberships in every tenant (to choose a tenant); writing is tenant-only.
CREATE POLICY memberships_read   ON memberships FOR SELECT USING (tenant_id = current_tenant() OR user_id = current_app_user());
CREATE POLICY memberships_insert ON memberships FOR INSERT WITH CHECK (tenant_id = current_tenant());
CREATE POLICY memberships_update ON memberships FOR UPDATE USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant());
CREATE POLICY memberships_delete ON memberships FOR DELETE USING (tenant_id = current_tenant());

-- The worker claims jobs of every tenant; it reaches tenant DATA only through the tenant policies.
CREATE POLICY jobs_worker ON jobs TO stockpilot_worker USING (true) WITH CHECK (true);

-- ---------------------------------------------------------------- append-only
CREATE TRIGGER audit_events_append_only BEFORE UPDATE OR DELETE ON audit_events FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events FOR EACH STATEMENT EXECUTE FUNCTION forbid_mutation();

-- ---------------------------------------------------------------- privileges
GRANT SELECT ON tenants, users TO stockpilot_app;
GRANT SELECT, UPDATE ON stores TO stockpilot_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON memberships, membership_stores, idempotency_keys TO stockpilot_app;
GRANT SELECT, INSERT ON audit_events, jobs TO stockpilot_app;
GRANT SELECT ON tenants, stores, memberships, membership_stores TO stockpilot_worker;
GRANT SELECT, INSERT ON audit_events TO stockpilot_worker;
GRANT SELECT, INSERT, UPDATE ON jobs TO stockpilot_worker;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO stockpilot_app, stockpilot_worker;
