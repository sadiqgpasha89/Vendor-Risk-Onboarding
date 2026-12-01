-- Immutable policy versions, sign-offs and activations (deployment-wide), and decision snapshots.
CREATE TABLE IF NOT EXISTS policy_versions(version TEXT PRIMARY KEY, pack TEXT, snapshot JSONB, created_by TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS policy_signoffs(signoff_id TEXT PRIMARY KEY, version TEXT NOT NULL, capacity TEXT NOT NULL, user_id TEXT NOT NULL,
  user_tenant TEXT, rationale TEXT, benchmark_sha TEXT, signed_at TEXT, UNIQUE(version, capacity), UNIQUE(version, user_id));
CREATE TABLE IF NOT EXISTS policy_activation_log(seq BIGINT PRIMARY KEY, version TEXT NOT NULL, effective_from TEXT NOT NULL, activated_by TEXT,
  activated_at TEXT, activation_id TEXT, kind TEXT);
ALTER TABLE policy_activations ADD COLUMN IF NOT EXISTS version TEXT;
ALTER TABLE policy_activations ADD COLUMN IF NOT EXISTS effective_from TEXT;
ALTER TABLE policy_activations ADD COLUMN IF NOT EXISTS kind TEXT;
ALTER TABLE assessments ADD COLUMN IF NOT EXISTS policy_version TEXT;
ALTER TABLE assessments ADD COLUMN IF NOT EXISTS assumptions JSONB;
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS policy_version TEXT;
CREATE OR REPLACE FUNCTION policy_record_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $$;
DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['policy_versions','policy_signoffs','policy_activation_log']
  LOOP
    EXECUTE format('DROP TRIGGER IF EXISTS append_only ON %I', t);
    EXECUTE format('CREATE TRIGGER append_only BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION policy_record_immutable()', t);
    EXECUTE format('DROP TRIGGER IF EXISTS no_truncate ON %I', t);
    EXECUTE format('CREATE TRIGGER no_truncate BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION policy_record_immutable()', t);
  END LOOP;
END $$;
