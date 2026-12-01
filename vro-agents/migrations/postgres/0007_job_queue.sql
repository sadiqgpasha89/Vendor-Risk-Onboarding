-- Durable queue: leases, retries, dead letter and atomic de-duplication (ADR-0016).
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS dedup_key TEXT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS payload JSONB;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS max_attempts INTEGER NOT NULL DEFAULT 5;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS rerun INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS run_after TEXT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS lease_owner TEXT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS lease_expires TEXT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS heartbeat_at TEXT;
-- jobs left over from the in-process runner cannot be resumed
UPDATE jobs SET status = 'FAILED', error = 'superseded by the durable queue; re-submit' WHERE status IN ('QUEUED','RUNNING') AND dedup_key IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_live ON jobs(tenant_id, dedup_key) WHERE status IN ('QUEUED','RUNNING');
CREATE INDEX IF NOT EXISTS ix_jobs_ready ON jobs(tenant_id, status, run_after);
