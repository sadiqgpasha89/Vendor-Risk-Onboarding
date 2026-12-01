-- Shared, versioned sanctions / PEP lists (deployment-wide reference data, not tenant data) and provenance on screening results.
CREATE TABLE IF NOT EXISTS sanctions_versions(version_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, list_name TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN('STAGED','ACTIVE','SUPERSEDED','HELD','REJECTED','FAILED')), kind TEXT, jurisdiction TEXT,
  licence_basis TEXT, synthetic INTEGER NOT NULL, dataset_version TEXT, published_at TEXT, effective_at TEXT, retrieved_at TEXT,
  checksum TEXT, entity_checksum TEXT, signed_by TEXT, entity_count INTEGER, entities JSONB, parser_result JSONB, created_by TEXT,
  created_at TEXT, activated_at TEXT, activated_by TEXT, resolved_by TEXT, resolution TEXT, seq BIGINT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS ux_sanctions_active ON sanctions_versions(source_id) WHERE status = 'ACTIVE';
CREATE INDEX IF NOT EXISTS ix_sanctions_source ON sanctions_versions(source_id, seq);
ALTER TABLE screening_results ADD COLUMN IF NOT EXISTS superseded_at TEXT;
ALTER TABLE screening_results ADD COLUMN IF NOT EXISTS stale_reason TEXT;
-- A list update must re-screen every tenant, which row-level security otherwise hides: expose tenant ids only.
CREATE OR REPLACE FUNCTION vro_list_tenants() RETURNS SETOF text LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, :schema AS
$$ SELECT tenant_id FROM tenant ORDER BY tenant_id $$;
DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'vro_app') THEN
    REVOKE ALL ON FUNCTION vro_list_tenants() FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION vro_list_tenants() TO vro_app, vro_system;
    GRANT SELECT, INSERT, UPDATE ON sanctions_versions TO vro_app, vro_system;
  END IF;
END $$;
