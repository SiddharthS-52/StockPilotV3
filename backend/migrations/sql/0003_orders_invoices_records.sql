-- 0003: purchase orders, supplier invoices, records held for review, markdown labels.

CREATE TABLE purchase_orders (
  tenant_id   uuid NOT NULL,
  store_id    uuid NOT NULL,
  order_id    text NOT NULL,
  supplier_id text NOT NULL,
  created_on  date NOT NULL,
  delivery_on date NOT NULL,
  status      text NOT NULL CHECK (status IN ('Draft', 'Placed', 'Partially received', 'Received', 'Closed short', 'Cancelled')),
  notes       text NOT NULL DEFAULT '',
  PRIMARY KEY (tenant_id, store_id, order_id),
  FOREIGN KEY (tenant_id, store_id, supplier_id) REFERENCES suppliers (tenant_id, store_id, supplier_id)
);
CREATE UNIQUE INDEX one_draft_per_supplier ON purchase_orders (tenant_id, store_id, supplier_id) WHERE status = 'Draft';

CREATE TABLE purchase_order_lines (
  tenant_id    uuid NOT NULL,
  store_id     uuid NOT NULL,
  order_id     text NOT NULL,
  sku          text NOT NULL,
  qty_ordered  numeric(12,3) NOT NULL CHECK (qty_ordered > 0),
  qty_received numeric(12,3) NOT NULL DEFAULT 0 CHECK (qty_received >= 0),
  unit_cost    numeric(12,4) NOT NULL CHECK (unit_cost > 0),
  case_pack    int NOT NULL CHECK (case_pack > 0),
  PRIMARY KEY (tenant_id, store_id, order_id, sku),
  CHECK (qty_ordered = floor(qty_ordered / case_pack) * case_pack),               -- whole cases only
  FOREIGN KEY (tenant_id, store_id, order_id) REFERENCES purchase_orders (tenant_id, store_id, order_id),
  FOREIGN KEY (tenant_id, store_id, sku) REFERENCES products (tenant_id, store_id, sku)
);

CREATE TABLE invoices (
  tenant_id    uuid NOT NULL,
  store_id     uuid NOT NULL,
  invoice_id   text NOT NULL,
  supplier_id  text NOT NULL,
  invoice_no   text NOT NULL,
  invoice_date date NOT NULL,
  source_name  text NOT NULL,
  file_key     text,                                          -- the original document in object storage
  status       text NOT NULL DEFAULT 'Pending' CHECK (status IN ('Pending', 'Posted', 'Cancelled')),
  order_id     text,
  PRIMARY KEY (tenant_id, store_id, invoice_id),
  UNIQUE (tenant_id, store_id, supplier_id, invoice_no),
  FOREIGN KEY (tenant_id, store_id, supplier_id) REFERENCES suppliers (tenant_id, store_id, supplier_id),
  FOREIGN KEY (tenant_id, store_id, order_id) REFERENCES purchase_orders (tenant_id, store_id, order_id)
);

CREATE TABLE invoice_lines (
  tenant_id    uuid NOT NULL,
  store_id     uuid NOT NULL,
  line_id      text NOT NULL,
  invoice_id   text NOT NULL,
  line_no      int NOT NULL,
  supplier_sku text NOT NULL,
  description  text NOT NULL,
  sku          text,
  qty_billed   numeric(12,3) NOT NULL CHECK (qty_billed >= 0),
  qty_received numeric(12,3) CHECK (qty_received >= 0),           -- NULL until a person confirms the delivery
  unit_cost    numeric(12,4) NOT NULL CHECK (unit_cost > 0),
  best_before  date,
  match_note   text NOT NULL DEFAULT '',
  PRIMARY KEY (tenant_id, store_id, line_id),
  FOREIGN KEY (tenant_id, store_id, invoice_id) REFERENCES invoices (tenant_id, store_id, invoice_id),
  FOREIGN KEY (tenant_id, store_id, sku) REFERENCES products (tenant_id, store_id, sku)
);

CREATE TABLE quarantine_items (
  tenant_id       uuid NOT NULL,
  store_id        uuid NOT NULL,
  issue_id        text NOT NULL,
  issue_type      text NOT NULL CHECK (issue_type IN ('unidentified_sale', 'impossible_count')),
  source_ref      text NOT NULL DEFAULT '',
  sku             text NOT NULL DEFAULT '',
  day             date NOT NULL,
  description     text NOT NULL DEFAULT '',
  reported_qty    numeric(12,3),
  unit_price      numeric(12,4),
  reported_onhand numeric(12,3),
  status          text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
  resolution      text NOT NULL DEFAULT '',
  PRIMARY KEY (tenant_id, store_id, issue_id),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);

CREATE TABLE markdown_labels (
  tenant_id    uuid NOT NULL,
  store_id     uuid NOT NULL,
  markdown_id  text NOT NULL,
  day          date NOT NULL,
  sku          text NOT NULL,
  lot_id       text,
  old_price    numeric(12,4) NOT NULL CHECK (old_price > 0),
  new_price    numeric(12,4) NOT NULL CHECK (new_price > 0),
  qty_eligible numeric(12,3) NOT NULL CHECK (qty_eligible > 0),
  status       text NOT NULL DEFAULT 'Label prepared',
  note         text NOT NULL DEFAULT '',
  PRIMARY KEY (tenant_id, store_id, markdown_id),
  FOREIGN KEY (tenant_id, store_id, sku) REFERENCES products (tenant_id, store_id, sku),
  FOREIGN KEY (tenant_id, store_id, lot_id) REFERENCES inventory_lots (tenant_id, store_id, lot_id)
);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['purchase_orders', 'purchase_order_lines', 'invoices', 'invoice_lines', 'quarantine_items', 'markdown_labels'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_tenant()) '
                   'WITH CHECK (tenant_id = current_tenant())', t);
  END LOOP;
END
$$;

GRANT SELECT, INSERT, UPDATE ON purchase_orders, purchase_order_lines, invoices, invoice_lines, quarantine_items TO stockpilot_app;
GRANT SELECT, INSERT ON markdown_labels TO stockpilot_app;
GRANT SELECT, INSERT, UPDATE ON purchase_orders, purchase_order_lines, invoices, invoice_lines, quarantine_items TO stockpilot_worker;
GRANT SELECT, INSERT ON markdown_labels TO stockpilot_worker;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO stockpilot_app, stockpilot_worker;
