-- 0007: a job remembers the request that queued it, so a failed job leads back to the request (and tenant) that caused it.
ALTER TABLE jobs ADD COLUMN request_id text CHECK (request_id IS NULL OR length(request_id) <= 64);
