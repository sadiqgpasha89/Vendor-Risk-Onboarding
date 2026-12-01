-- Original uploaded bytes, processing state and evidence waivers (docs/DOCUMENTS.md).
ALTER TABLE documents ADD COLUMN IF NOT EXISTS storage_key TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS status_reason TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS processed_at TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS requested_type TEXT;
CREATE TABLE IF NOT EXISTS document_blobs(storage_key TEXT NOT NULL, seq INTEGER NOT NULL, tenant_id TEXT NOT NULL, data BYTEA NOT NULL,
  PRIMARY KEY(storage_key, seq));
CREATE TABLE IF NOT EXISTS evidence_waivers(waiver_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, case_id TEXT NOT NULL, doc_type TEXT,
  doc_id TEXT, rationale TEXT, waived_by TEXT, role TEXT, created_at TEXT, expires_at TEXT);
CREATE INDEX IF NOT EXISTS ix_waivers_case ON evidence_waivers(case_id);
