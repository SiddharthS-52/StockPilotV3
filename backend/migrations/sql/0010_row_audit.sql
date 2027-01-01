-- 0010: every change to business state is audited by the database itself (plan step 3.3).
-- The application also writes events that say WHY something happened (`workflow.approve`, `team.role_changed`, ...). These triggers write what
-- CHANGED (`row.insert`, `row.update`, `row.delete` with the row before and after, who did it and under which request), in the same
-- transaction as the change, for any code path, including ones not written yet. The histories that are already append-only (ledger, lot and
-- value events, analysis snapshots, workflow events) are their own record and are not repeated here.

CREATE INDEX audit_events_by_entity ON audit_events (tenant_id, entity_type, entity_id, id DESC);
CREATE INDEX audit_events_by_actor  ON audit_events (tenant_id, actor_user_id, id DESC);

CREATE FUNCTION audit_row_change() RETURNS trigger LANGUAGE plpgsql AS
$$
DECLARE
  keys      text[] := string_to_array(TG_ARGV[0], ',');
  hidden    text[] := COALESCE(string_to_array(NULLIF(TG_ARGV[1], ''), ','), '{}'::text[]);   -- columns that must never be copied (token hashes)
  before_j  jsonb;
  after_j   jsonb;
  current_j jsonb;
BEGIN
  IF TG_OP IN ('UPDATE', 'DELETE') THEN before_j := to_jsonb(OLD) - hidden; END IF;
  IF TG_OP IN ('INSERT', 'UPDATE') THEN after_j := to_jsonb(NEW) - hidden; END IF;
  IF TG_OP = 'UPDATE' AND before_j = after_j THEN RETURN NEW; END IF;                          -- nothing visible changed
  current_j := COALESCE(after_j, before_j);
  INSERT INTO audit_events (tenant_id, store_id, actor_user_id, action, entity_type, entity_id, before_json, after_json, request_id)
  VALUES ((current_j ->> 'tenant_id')::uuid, NULLIF(current_j ->> 'store_id', '')::uuid, current_app_user(), 'row.' || lower(TG_OP), TG_TABLE_NAME,
          (SELECT string_agg(current_j ->> k, ':') FROM unnest(keys) AS k), before_j, after_j, NULLIF(current_setting('app.request_id', true), ''));
  RETURN COALESCE(NEW, OLD);
END
$$;

DO $$
DECLARE spec text[];
BEGIN
  FOREACH spec SLICE 1 IN ARRAY ARRAY[
    ARRAY['stores', 'id', ''], ARRAY['memberships', 'id', ''], ARRAY['membership_stores', 'membership_id,store_id', ''],
    ARRAY['invitations', 'id', 'token_hash'], ARRAY['invitation_stores', 'invitation_id,store_id', ''],
    ARRAY['products', 'sku', ''], ARRAY['suppliers', 'supplier_id', ''], ARRAY['supplier_items', 'supplier_id,supplier_sku', ''],
    ARRAY['policies', 'category', ''], ARRAY['sales_complete_days', 'day', ''], ARRAY['inventory_lots', 'lot_id', ''],
    ARRAY['quarantine_items', 'issue_id', ''], ARRAY['purchase_orders', 'order_id', ''], ARRAY['purchase_order_lines', 'order_id,sku', ''],
    ARRAY['invoices', 'invoice_id', ''], ARRAY['invoice_lines', 'line_id', ''], ARRAY['counts', 'id', ''],
    ARRAY['markdown_labels', 'markdown_id', ''], ARRAY['workflow_policies', 'store_id', '']] LOOP
    EXECUTE format('CREATE TRIGGER %I AFTER INSERT OR UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION audit_row_change(%L, %L)',
                   spec[1] || '_audit', spec[1], spec[2], spec[3]);
  END LOOP;
END
$$;
