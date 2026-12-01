DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['llm_budgets','llm_calls']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_setting('app.tenant_id', true))
                      WITH CHECK (tenant_id = current_setting('app.tenant_id', true))$p$, t);
  END LOOP;
END $$;
GRANT SELECT, INSERT, UPDATE ON llm_budgets TO vro_app, vro_system;
GRANT SELECT, INSERT ON llm_calls, llm_releases, llm_release_reviews TO vro_app, vro_system;
