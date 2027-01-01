-- 0009: the approval workflow (plan step 3.2): items that move draft -> pending approval -> approved -> executed, with every move recorded.

CREATE TABLE workflow_items (
  id              uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL,
  store_id        uuid NOT NULL,
  kind            text NOT NULL CHECK (kind IN ('purchase_order')),
  state           text NOT NULL DEFAULT 'draft' CHECK (state IN ('draft', 'pending_approval', 'approved', 'rejected', 'executed', 'failed', 'cancelled')),
  title           text NOT NULL CHECK (length(btrim(title)) > 0),
  payload         jsonb NOT NULL,                                   -- what would be done: supplier, delivery date, lines
  total_value     numeric(14,2) NOT NULL DEFAULT 0 CHECK (total_value >= 0),
  findings        jsonb NOT NULL DEFAULT '[]'::jsonb,               -- the latest policy checks
  source          jsonb NOT NULL DEFAULT '{}'::jsonb,               -- which recommendations this came from
  version         int  NOT NULL DEFAULT 1,                          -- edits must say which version they saw
  idempotency_key text CHECK (idempotency_key IS NULL OR length(idempotency_key) BETWEEN 1 AND 128),
  created_by      uuid NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  submitted_by    uuid,
  submitted_at    timestamptz,
  decided_by      uuid,
  decided_role    text,
  decided_at      timestamptz,
  decision_note   text NOT NULL DEFAULT '',
  executed_at     timestamptz,
  result          jsonb,
  error           text,
  request_id      text CHECK (request_id IS NULL OR length(request_id) <= 64),
  PRIMARY KEY (tenant_id, store_id, id),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id),
  CHECK (state = 'draft' OR state = 'cancelled' OR submitted_by IS NOT NULL),
  CHECK (state NOT IN ('approved', 'rejected', 'executed', 'failed') OR decided_by IS NOT NULL),
  CHECK (state <> 'executed' OR (executed_at IS NOT NULL AND result IS NOT NULL)),
  CHECK (state <> 'failed' OR error IS NOT NULL)
);
CREATE UNIQUE INDEX workflow_items_idempotency ON workflow_items (tenant_id, store_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX workflow_items_by_state ON workflow_items (tenant_id, store_id, state, created_at DESC);

CREATE TABLE workflow_events (
  id            bigint GENERATED ALWAYS AS IDENTITY,
  tenant_id     uuid NOT NULL,
  store_id      uuid NOT NULL,
  item_id       uuid NOT NULL,
  action        text NOT NULL,
  from_state    text,
  to_state      text NOT NULL,
  actor_user_id uuid,
  actor_role    text,
  note          text NOT NULL DEFAULT '',
  before_json   jsonb,
  after_json    jsonb,
  request_id    text CHECK (request_id IS NULL OR length(request_id) <= 64),
  at            timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, store_id, id),
  FOREIGN KEY (tenant_id, store_id, item_id) REFERENCES workflow_items (tenant_id, store_id, id)
);
CREATE INDEX workflow_events_by_item ON workflow_events (tenant_id, store_id, item_id, id);

CREATE TABLE workflow_policies (
  tenant_id            uuid NOT NULL,
  store_id             uuid NOT NULL,
  weekly_budget        numeric(14,2) CHECK (weekly_budget IS NULL OR weekly_budget >= 0),
  owner_approval_above numeric(14,2) CHECK (owner_approval_above IS NULL OR owner_approval_above >= 0),
  updated_by           uuid,
  updated_at           timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, store_id),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);

-- One approved item places at most one purchase order, whatever the application does.
ALTER TABLE purchase_orders ADD COLUMN workflow_item_id uuid;
CREATE UNIQUE INDEX purchase_orders_one_per_workflow_item ON purchase_orders (tenant_id, store_id, workflow_item_id) WHERE workflow_item_id IS NOT NULL;

-- The database refuses a move the state machine does not allow, and any change to what would be done once it is no longer a draft.
CREATE FUNCTION workflow_items_guard() RETURNS trigger LANGUAGE plpgsql AS
$$
BEGIN
  IF NEW.id <> OLD.id OR NEW.tenant_id <> OLD.tenant_id OR NEW.store_id <> OLD.store_id OR NEW.kind <> OLD.kind
     OR NEW.created_by <> OLD.created_by OR NEW.created_at <> OLD.created_at THEN
    RAISE EXCEPTION 'a workflow item keeps its identity' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF NEW.state <> OLD.state THEN
    IF (OLD.state, NEW.state) NOT IN (('draft', 'pending_approval'), ('pending_approval', 'draft'), ('pending_approval', 'approved'),
        ('pending_approval', 'rejected'), ('approved', 'executed'), ('approved', 'failed'), ('failed', 'approved'),
        ('draft', 'cancelled'), ('pending_approval', 'cancelled'), ('failed', 'cancelled')) THEN
      RAISE EXCEPTION 'illegal workflow transition % -> %', OLD.state, NEW.state USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF NEW.payload IS DISTINCT FROM OLD.payload OR NEW.total_value IS DISTINCT FROM OLD.total_value THEN
      RAISE EXCEPTION 'what would be done cannot change while the item moves' USING ERRCODE = 'integrity_constraint_violation';
    END IF;
  ELSIF OLD.state <> 'draft' AND (NEW.payload IS DISTINCT FROM OLD.payload OR NEW.total_value IS DISTINCT FROM OLD.total_value) THEN
    RAISE EXCEPTION 'only a draft can be edited' USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  NEW.updated_at := now();
  RETURN NEW;
END
$$;
CREATE TRIGGER workflow_items_guard BEFORE UPDATE ON workflow_items FOR EACH ROW EXECUTE FUNCTION workflow_items_guard();
CREATE TRIGGER workflow_items_no_delete BEFORE DELETE ON workflow_items FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER workflow_items_no_truncate BEFORE TRUNCATE ON workflow_items FOR EACH STATEMENT EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER workflow_events_append_only BEFORE UPDATE OR DELETE ON workflow_events FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER workflow_events_no_truncate BEFORE TRUNCATE ON workflow_events FOR EACH STATEMENT EXECUTE FUNCTION forbid_mutation();

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['workflow_items', 'workflow_events', 'workflow_policies'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())', t);
  END LOOP;
END
$$;

GRANT SELECT, INSERT, UPDATE ON workflow_items, workflow_policies TO stockpilot_app;
GRANT SELECT, INSERT ON workflow_events TO stockpilot_app;
GRANT SELECT ON workflow_items, workflow_events, workflow_policies TO stockpilot_worker;
