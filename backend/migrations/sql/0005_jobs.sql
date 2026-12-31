-- 0005: background jobs that can be retried, and a dead-letter state people can see and act on.
-- (The `jobs` table itself dates from 0001; statuses: queued -> running -> done | dead. `dead` IS the dead-letter queue.)

ALTER TABLE jobs
  ADD COLUMN max_attempts int NOT NULL DEFAULT 5 CHECK (max_attempts BETWEEN 1 AND 20),
  ADD COLUMN retry_count  int NOT NULL DEFAULT 0,          -- how many times a person sent it back to the queue
  ADD COLUMN started_at   timestamptz,
  ADD COLUMN finished_at  timestamptz,
  ADD COLUMN lease        uuid,                            -- whoever holds it now; only the holder may finish it
  ADD COLUMN dedupe_key   text CHECK (dedupe_key IS NULL OR length(btrim(dedupe_key)) > 0),
  ADD COLUMN created_by   uuid REFERENCES users (id),
  ADD COLUMN attempt_log  jsonb NOT NULL DEFAULT '[]'::jsonb,   -- every attempt: number, outcome, error, time
  ADD CONSTRAINT jobs_kind_not_blank CHECK (length(btrim(kind)) > 0),
  ADD CONSTRAINT jobs_state_shape CHECK (
    (status = 'running') = (lease IS NOT NULL) AND (status IN ('done', 'dead')) = (finished_at IS NOT NULL));

-- Asking twice for the same thing while it is still pending or running gives one job.
CREATE UNIQUE INDEX jobs_one_active_per_dedupe ON jobs (tenant_id, kind, dedupe_key)
  WHERE dedupe_key IS NOT NULL AND status IN ('queued', 'running');
CREATE INDEX jobs_by_status ON jobs (tenant_id, status, created_at DESC);

-- People (through the API, as the app role) may send a DEAD job back to the queue, and nothing else about a job.
CREATE FUNCTION app_retry_job(p_job bigint) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS
$$
DECLARE v_status text;
BEGIN
  SELECT status INTO v_status FROM jobs WHERE id = p_job AND tenant_id = current_tenant() FOR UPDATE;
  IF NOT FOUND THEN RETURN 'not_found'; END IF;
  IF v_status <> 'dead' THEN RETURN 'not_dead'; END IF;
  BEGIN
    UPDATE jobs SET status = 'queued', attempts = 0, run_after = now(), locked_at = NULL, lease = NULL, finished_at = NULL,
                    retry_count = retry_count + 1
     WHERE id = p_job;
  EXCEPTION WHEN unique_violation THEN
    RETURN 'duplicate';                                    -- the same work is already queued or running
  END;
  RETURN 'retried';
END
$$;
REVOKE ALL ON FUNCTION app_retry_job(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_retry_job(bigint) TO stockpilot_app;
