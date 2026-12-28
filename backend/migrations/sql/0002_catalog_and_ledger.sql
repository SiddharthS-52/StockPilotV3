-- 0002: a store's catalogue and its append-only inventory ledger (ADR 0003).
-- Every table carries (tenant_id, store_id) and references its parents through COMPOSITE foreign keys,
-- so a row can never point at another tenant's or another store's data.

CREATE TABLE products (
  tenant_id       uuid NOT NULL,
  store_id        uuid NOT NULL,
  sku             text NOT NULL CHECK (length(btrim(sku)) > 0),
  item_name       text NOT NULL,
  category        text NOT NULL,
  barcode         text NOT NULL DEFAULT '',
  unit            text NOT NULL DEFAULT 'each',
  unit_price      numeric(12,4) NOT NULL CHECK (unit_price > 0),
  unit_cost       numeric(12,4) CHECK (unit_cost > 0),
  price_sensitive smallint NOT NULL DEFAULT 0 CHECK (price_sensitive IN (0, 1)),
  tax_class       text NOT NULL DEFAULT 'Review GST/HST',
  active          boolean NOT NULL DEFAULT true,
  PRIMARY KEY (tenant_id, store_id, sku),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);
CREATE INDEX products_barcode ON products (tenant_id, store_id, barcode) WHERE barcode <> '';

CREATE TABLE suppliers (
  tenant_id         uuid NOT NULL,
  store_id          uuid NOT NULL,
  supplier_id       text NOT NULL,
  supplier_name     text NOT NULL,
  supplier_type     text NOT NULL CHECK (supplier_type IN ('Wholesale', 'DSD', 'Cash & Carry')),
  order_weekdays    text NOT NULL,
  delivery_weekdays text NOT NULL,
  order_cutoff      text NOT NULL CHECK (order_cutoff ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'),
  minimum_order     numeric(12,2) NOT NULL CHECK (minimum_order >= 0),
  lead_days         int NOT NULL CHECK (lead_days BETWEEN 0 AND 21),
  PRIMARY KEY (tenant_id, store_id, supplier_id),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);

CREATE TABLE supplier_items (
  tenant_id      uuid NOT NULL,
  store_id       uuid NOT NULL,
  supplier_id    text NOT NULL,
  supplier_sku   text NOT NULL,
  sku            text NOT NULL,
  case_pack      int NOT NULL CHECK (case_pack > 0),
  last_case_cost numeric(12,2),
  preferred      smallint NOT NULL DEFAULT 1 CHECK (preferred IN (0, 1)),
  PRIMARY KEY (tenant_id, store_id, supplier_id, supplier_sku),
  FOREIGN KEY (tenant_id, store_id, supplier_id) REFERENCES suppliers (tenant_id, store_id, supplier_id),
  FOREIGN KEY (tenant_id, store_id, sku) REFERENCES products (tenant_id, store_id, sku)
);

CREATE TABLE policies (
  tenant_id        uuid NOT NULL,
  store_id         uuid NOT NULL,
  category         text NOT NULL,
  low_days         int NOT NULL,
  target_days      int NOT NULL,
  high_days        int NOT NULL,
  lead_days        int NOT NULL CHECK (lead_days BETWEEN 0 AND 21),
  target_margin    numeric(5,4) NOT NULL CHECK (target_margin BETWEEN 0.05 AND 0.80),
  track_dates      smallint NOT NULL CHECK (track_dates IN (0, 1)),
  silent_zero_days int NOT NULL CHECK (silent_zero_days >= 1),
  max_markdown_pct numeric(5,4) NOT NULL CHECK (max_markdown_pct BETWEEN 0 AND 0.80),
  PRIMARY KEY (tenant_id, store_id, category),
  CHECK (0 < low_days AND low_days < target_days AND target_days < high_days AND high_days <= 180),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);

-- ---------------------------------------------------------------- imports and the ledger
CREATE TABLE import_batches (
  id              uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL,
  store_id        uuid NOT NULL,
  source_type     text NOT NULL,
  file_key        text,                              -- the original upload in object storage
  file_sha256     text,
  idempotency_key text NOT NULL,
  status          text NOT NULL DEFAULT 'posted' CHECK (status IN ('posted', 'failed', 'reverted')),
  summary         jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_by      uuid,
  created_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, store_id, id),
  UNIQUE (tenant_id, store_id, idempotency_key),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);

CREATE TABLE ledger_entries (
  id                bigint GENERATED ALWAYS AS IDENTITY,
  tenant_id         uuid NOT NULL,
  store_id          uuid NOT NULL,
  sku               text NOT NULL,
  occurred_on       date NOT NULL,                    -- business date in the store's time zone
  recorded_at       timestamptz NOT NULL DEFAULT now(),
  kind              text NOT NULL CHECK (kind IN ('opening', 'sale', 'receipt', 'adjustment', 'waste', 'donation', 'surplus_sale')),
  quantity_delta    numeric(12,3) NOT NULL,
  unit_price        numeric(12,4),
  unit_cost         numeric(12,4),
  affects_stock     boolean NOT NULL DEFAULT true,
  source_type       text NOT NULL CHECK (source_type IN ('opening', 'history_import', 'daily_import', 'receipt_import',
                                         'invoice', 'count', 'disposition', 'resolved_pos', 'reversal', 'manual')),
  source_ref        text,
  source_revision   int NOT NULL DEFAULT 1,
  batch_id          uuid,
  scope_key         text,
  revision          int NOT NULL DEFAULT 1,
  reverses_entry_id bigint,
  lot_id            text,
  note              text NOT NULL DEFAULT '',
  created_by        uuid,
  PRIMARY KEY (tenant_id, store_id, id),
  FOREIGN KEY (tenant_id, store_id, sku) REFERENCES products (tenant_id, store_id, sku),
  FOREIGN KEY (tenant_id, store_id, batch_id) REFERENCES import_batches (tenant_id, store_id, id),
  FOREIGN KEY (tenant_id, store_id, reverses_entry_id) REFERENCES ledger_entries (tenant_id, store_id, id),
  -- the sign of the delta must agree with the kind; a reversal carries the opposite sign of what it cancels
  CHECK (reverses_entry_id IS NOT NULL OR kind IN ('opening', 'adjustment')
         OR (kind IN ('sale', 'waste', 'donation', 'surplus_sale') AND quantity_delta <= 0)
         OR (kind = 'receipt' AND quantity_delta >= 0)),
  CHECK (kind <> 'opening' OR reverses_entry_id IS NULL)
);
CREATE UNIQUE INDEX ledger_reverses_once   ON ledger_entries (tenant_id, store_id, reverses_entry_id) WHERE reverses_entry_id IS NOT NULL;
CREATE UNIQUE INDEX ledger_scope_revision  ON ledger_entries (tenant_id, store_id, scope_key, revision)
  WHERE reverses_entry_id IS NULL AND scope_key IS NOT NULL;                         -- two racing uploads cannot both post
CREATE UNIQUE INDEX ledger_source_once     ON ledger_entries (tenant_id, store_id, source_type, source_ref, source_revision)
  WHERE reverses_entry_id IS NULL AND source_ref IS NOT NULL;                        -- one invoice line, one receipt
CREATE UNIQUE INDEX ledger_one_opening     ON ledger_entries (tenant_id, store_id, sku) WHERE kind = 'opening';
CREATE INDEX ledger_read ON ledger_entries (tenant_id, store_id, sku, occurred_on);

CREATE TABLE counts (
  id          bigint GENERATED ALWAYS AS IDENTITY,
  tenant_id   uuid NOT NULL,
  store_id    uuid NOT NULL,
  sku         text NOT NULL,
  counted_on  date NOT NULL,
  expected    numeric(12,3) NOT NULL,
  counted     numeric(12,3) NOT NULL CHECK (counted >= 0),
  entry_id    bigint,
  recorded_at timestamptz NOT NULL DEFAULT now(),
  created_by  uuid,
  PRIMARY KEY (tenant_id, store_id, id),
  FOREIGN KEY (tenant_id, store_id, sku) REFERENCES products (tenant_id, store_id, sku),
  FOREIGN KEY (tenant_id, store_id, entry_id) REFERENCES ledger_entries (tenant_id, store_id, id)
);

CREATE TABLE sales_complete_days (
  tenant_id uuid NOT NULL,
  store_id  uuid NOT NULL,
  day       date NOT NULL,
  PRIMARY KEY (tenant_id, store_id, day),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);

-- ---------------------------------------------------------------- lots, cost and price history
CREATE TABLE inventory_lots (
  tenant_id        uuid NOT NULL,
  store_id         uuid NOT NULL,
  lot_id           text NOT NULL,
  sku              text NOT NULL,
  received_on      date NOT NULL,
  best_before      date CHECK (best_before IS NULL OR best_before >= received_on),
  units            numeric(12,3) NOT NULL CHECK (units >= 0),
  unit_cost        numeric(12,4),
  source_type      text NOT NULL,
  source_ref       text,
  receipt_entry_id bigint,
  status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'voided')),
  PRIMARY KEY (tenant_id, store_id, lot_id),
  FOREIGN KEY (tenant_id, store_id, sku) REFERENCES products (tenant_id, store_id, sku),
  FOREIGN KEY (tenant_id, store_id, receipt_entry_id) REFERENCES ledger_entries (tenant_id, store_id, id)
);

CREATE TABLE lot_events (
  id          bigint GENERATED ALWAYS AS IDENTITY,
  tenant_id   uuid NOT NULL,
  store_id    uuid NOT NULL,
  lot_id      text NOT NULL,
  event       text NOT NULL,
  detail      text NOT NULL DEFAULT '',
  actor       uuid,
  occurred_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, store_id, id),
  FOREIGN KEY (tenant_id, store_id, lot_id) REFERENCES inventory_lots (tenant_id, store_id, lot_id)
);

CREATE TABLE value_events (                                   -- cost and selling-price history (plan step 1.5)
  id              bigint GENERATED ALWAYS AS IDENTITY,
  tenant_id       uuid NOT NULL,
  store_id        uuid NOT NULL,
  attribute       text NOT NULL CHECK (attribute IN ('unit_cost', 'unit_price')),
  sku             text NOT NULL,
  effective_on    date NOT NULL,
  old_value       numeric(12,4),
  new_value       numeric(12,4) CHECK (new_value IS NULL OR new_value > 0),
  source_type     text NOT NULL CHECK (source_type IN ('opening', 'invoice', 'receipt_import', 'manual', 'migration', 'revert')),
  source_ref      text,
  ledger_entry_id bigint,
  actor_user_id   uuid,
  actor_label     text NOT NULL CHECK (length(btrim(actor_label)) > 0),     -- who, as the domain recorded it
  note            text NOT NULL DEFAULT '',
  approved_by     text,
  reverts_id      bigint,
  recorded_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, store_id, id),
  FOREIGN KEY (tenant_id, store_id, sku) REFERENCES products (tenant_id, store_id, sku),
  FOREIGN KEY (tenant_id, store_id, ledger_entry_id) REFERENCES ledger_entries (tenant_id, store_id, id),
  FOREIGN KEY (tenant_id, store_id, reverts_id) REFERENCES value_events (tenant_id, store_id, id)
);
CREATE INDEX value_events_lookup ON value_events (tenant_id, store_id, attribute, sku, effective_on);

-- ---------------------------------------------------------------- append-only enforcement
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['ledger_entries', 'lot_events', 'value_events'] LOOP
    EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION forbid_mutation()', t || '_append_only', t);
    EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION forbid_mutation()', t || '_no_truncate', t);
  END LOOP;
END
$$;

-- ---------------------------------------------------------------- row-level security
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['products', 'suppliers', 'supplier_items', 'policies', 'import_batches', 'ledger_entries', 'counts',
                           'sales_complete_days', 'inventory_lots', 'lot_events', 'value_events'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_tenant()) '
                   'WITH CHECK (tenant_id = current_tenant())', t);
  END LOOP;
END
$$;

-- ---------------------------------------------------------------- privileges
GRANT SELECT, INSERT, UPDATE, DELETE ON products, suppliers, supplier_items, policies, sales_complete_days TO stockpilot_app;
GRANT SELECT, INSERT, UPDATE ON import_batches, inventory_lots, counts TO stockpilot_app;
GRANT SELECT, INSERT ON ledger_entries, lot_events, value_events TO stockpilot_app;     -- append-only: no UPDATE, no DELETE
GRANT SELECT, INSERT, UPDATE ON products, suppliers, supplier_items, policies, import_batches, inventory_lots, counts,
      sales_complete_days TO stockpilot_worker;
GRANT SELECT, INSERT ON ledger_entries, lot_events, value_events TO stockpilot_worker;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO stockpilot_app, stockpilot_worker;
