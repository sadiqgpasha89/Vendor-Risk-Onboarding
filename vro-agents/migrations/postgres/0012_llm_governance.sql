-- Persistent model budgets, per-call records and the model release register (docs/LLM_RELEASES.md).
CREATE TABLE IF NOT EXISTS llm_budgets(scope_key TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, limit_usd DOUBLE PRECISION, spent_usd DOUBLE PRECISION NOT NULL,
  reserved_usd DOUBLE PRECISION NOT NULL, alerted INTEGER, updated_at TEXT);
CREATE TABLE IF NOT EXISTS llm_calls(call_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, case_id TEXT, run_id TEXT, agent TEXT, task TEXT, provider TEXT,
  model TEXT, model_config JSONB, prompt_version TEXT, release_id TEXT, status TEXT, degraded INTEGER, fallback INTEGER, reason TEXT, tokens_in INTEGER,
  tokens_out INTEGER, cost_usd DOUBLE PRECISION, latency_ms INTEGER, created_at TEXT);
CREATE INDEX IF NOT EXISTS ix_llm_calls_case ON llm_calls(tenant_id, case_id);
CREATE TABLE IF NOT EXISTS llm_releases(report_id TEXT PRIMARY KEY, release_id TEXT NOT NULL, report JSONB, report_sha256 TEXT, submitted_by TEXT,
  submitted_at TEXT);
CREATE TABLE IF NOT EXISTS llm_release_reviews(review_id TEXT PRIMARY KEY, report_id TEXT NOT NULL, release_id TEXT NOT NULL, reviewer TEXT,
  decision TEXT, rationale TEXT, reviewed_at TEXT, seq BIGINT);
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS provider TEXT;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS degraded INTEGER;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS fallback INTEGER;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS release_id TEXT;
DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['llm_releases','llm_release_reviews']
  LOOP
    EXECUTE format('DROP TRIGGER IF EXISTS append_only ON %I', t);
    EXECUTE format('CREATE TRIGGER append_only BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION policy_record_immutable()', t);
    EXECUTE format('DROP TRIGGER IF EXISTS no_truncate ON %I', t);
    EXECUTE format('CREATE TRIGGER no_truncate BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION policy_record_immutable()', t);
  END LOOP;
END $$;
