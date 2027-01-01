-- 0006: let the running application ask which schema version it is talking to (the deploy's readiness check).
-- Alembic's own table is created by the owner; the restricted roles have no access to it unless it is granted.
GRANT SELECT ON alembic_version TO stockpilot_app, stockpilot_worker;
