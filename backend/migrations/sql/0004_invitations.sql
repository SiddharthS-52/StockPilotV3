-- 0004: team invitations, and letting members of a tenant see each other's names.

CREATE TABLE invitations (
  id          uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id   uuid NOT NULL REFERENCES tenants (id),
  email       text NOT NULL CHECK (email = lower(email) AND position('@' IN email) > 1),
  role        text NOT NULL CHECK (role IN ('owner', 'manager', 'staff')),
  token_hash  text NOT NULL UNIQUE,                       -- SHA-256 of a random 256-bit token; the token itself is shown once
  expires_at  timestamptz NOT NULL,
  created_by  uuid NOT NULL REFERENCES users (id),
  created_at  timestamptz NOT NULL DEFAULT now(),
  accepted_by uuid REFERENCES users (id),
  accepted_at timestamptz,
  PRIMARY KEY (tenant_id, id),
  CHECK ((accepted_at IS NULL) = (accepted_by IS NULL))
);
CREATE UNIQUE INDEX one_pending_invitation ON invitations (tenant_id, email) WHERE accepted_at IS NULL;

CREATE TABLE invitation_stores (
  tenant_id     uuid NOT NULL,
  invitation_id uuid NOT NULL,
  store_id      uuid NOT NULL,
  PRIMARY KEY (invitation_id, store_id),
  FOREIGN KEY (tenant_id, invitation_id) REFERENCES invitations (tenant_id, id),
  FOREIGN KEY (tenant_id, store_id) REFERENCES stores (tenant_id, id)
);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['invitations', 'invitation_stores'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_tenant()) '
                   'WITH CHECK (tenant_id = current_tenant())', t);
  END LOOP;
END
$$;

GRANT SELECT, INSERT, UPDATE ON invitations TO stockpilot_app;
GRANT SELECT, INSERT ON invitation_stores TO stockpilot_app;

-- A user can see themselves and the other members of the tenant they are working in, nobody else.
DROP POLICY users_self ON users;
CREATE POLICY users_visible ON users FOR SELECT USING (
  id = current_app_user()
  OR id IN (SELECT user_id FROM memberships WHERE tenant_id = current_tenant()));
