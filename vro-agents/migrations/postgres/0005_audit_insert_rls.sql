-- 0003 let any session append an audit row claiming any tenant. A tenant-scoped session may now write only its own rows; system events carry
-- no tenant. (Files ending in _rls.sql are applied only when row-level security is enabled.)
DROP POLICY IF EXISTS audit_insert ON audit_events;
CREATE POLICY audit_insert ON audit_events FOR INSERT
  WITH CHECK (tenant_id IS NULL OR tenant_id = current_setting('app.tenant_id', true));
-- 0004 may have run before the roles existed (row-level security enabled later): tighten its grants.
REVOKE ALL ON FUNCTION vro_list_tenants() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION vro_list_tenants() TO vro_app, vro_system;
GRANT SELECT, INSERT, UPDATE ON sanctions_versions TO vro_app, vro_system;
