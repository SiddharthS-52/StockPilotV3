-- 0008: analysis snapshots and recommendations (plan step 3.1).
-- A run is the engine's complete output for one store at one moment, kept exactly as computed. It is immutable: a later run is a new row.

CREATE TABLE analysis_runs (
  id                uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id         uuid NOT NULL,
  store_id          uuid NOT NULL,
  as_of             date NOT NULL,
  now_hour          int  NOT NULL CHECK (now_hour BETWEEN 0 AND 23),
  now_minute        int  NOT NULL CHECK (now_minute BETWEEN 0 AND 59),
  engine_version    text NOT NULL,
  input_fingerprint text NOT NULL CHECK (length(input_fingerprint) = 64),
  sku_count         int  NOT NULL CHECK (sku_count >= 0),
  duration_ms       int  NOT NULL CHECK (duration_ms >= 0),
  summary           jsonb NOT NULL,
  quality           jsonb NOT NULL,
  created_by        uuid,
  request_id        text CHECK (request_id IS NULL OR length(request_id) <= 64),
  created_at        timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, store_id, id),
  UNIQUE (tenant_id, store_id, as_of, now_hour, now_minute, engine_version, input_fingerprint),   -- the same inputs are the same run
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);
CREATE INDEX analysis_runs_latest ON analysis_runs (tenant_id, store_id, as_of DESC, created_at DESC);

CREATE TABLE analysis_tables (
  tenant_id uuid NOT NULL,
  store_id  uuid NOT NULL,
  run_id    uuid NOT NULL,
  name      text NOT NULL CHECK (name IN ('skus', 'categories', 'silent', 'order_lines', 'lots', 'markdowns', 'margins', 'counts', 'issues')),
  columns   jsonb NOT NULL,
  dtypes    jsonb NOT NULL,
  rows      jsonb NOT NULL,
  row_count int   NOT NULL CHECK (row_count >= 0),
  PRIMARY KEY (tenant_id, store_id, run_id, name),
  FOREIGN KEY (tenant_id, store_id, run_id) REFERENCES analysis_runs (tenant_id, store_id, id)
);

CREATE TABLE recommendations (
  id           uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id    uuid NOT NULL,
  store_id     uuid NOT NULL,
  run_id       uuid NOT NULL,
  kind         text NOT NULL CHECK (kind IN ('reorder', 'markdown', 'price', 'count', 'silent_check', 'data_issue')),
  subject_key  text NOT NULL CHECK (length(subject_key) > 0),    -- the same advice across runs: supplier:sku, lot, sku, issue
  sku          text,
  supplier_id  text,
  title        text NOT NULL,
  detail       text NOT NULL DEFAULT '',
  priority     numeric(14,4) NOT NULL,
  payload      jsonb NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, store_id, id),
  UNIQUE (tenant_id, store_id, run_id, kind, subject_key),
  FOREIGN KEY (tenant_id, store_id, run_id) REFERENCES analysis_runs (tenant_id, store_id, id)
);
CREATE INDEX recommendations_by_run ON recommendations (tenant_id, store_id, run_id, kind, priority DESC);

-- Snapshots are history: never edited, never deleted by the application.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['analysis_runs', 'analysis_tables', 'recommendations'] LOOP
    EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION forbid_mutation()', t || '_append_only', t);
    EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION forbid_mutation()', t || '_no_truncate', t);
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())', t);
  END LOOP;
END
$$;

GRANT SELECT, INSERT ON analysis_runs, analysis_tables, recommendations TO stockpilot_app, stockpilot_worker;
