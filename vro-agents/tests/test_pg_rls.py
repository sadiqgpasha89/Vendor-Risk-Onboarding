"""Tenant isolation enforced by a real PostgreSQL, with an owner role for migrations and a separate least-privilege application login.

Set VRO_TEST_DATABASE_URL to an administrator connection (it creates and drops a schema and login roles).
"""
import os
import unittest
import uuid
from unittest import mock

from evals.harness import load
from tests.asgi_client import Client
from tests.helpers import FROZEN
from vro import store_pg
from vro.agents.services import Services
from vro.api import build_app, create_app
from vro.config import Settings
from vro.pg_preflight import CHILD_TABLES, POLICIES, TENANT_TABLES
from vro.security import database_problems
from vro.util import set_now
from vro.workflow import Actor, Workflow

URL = os.environ.get("VRO_TEST_DATABASE_URL")
KEYS = {"tenant": "tenant_id", "vendor": "vendor_id", "ownership_edge": "edge_id", "cases": "case_id", "documents": "doc_id", "doc_chunks": "chunk_id",
        "claims": "claim_id", "screening_results": "screening_id", "assessments": "assessment_id", "findings": "finding_id",
        "questions": "question_id", "approvals": "approval_id", "gate_tasks": "task_id", "agent_runs": "run_id", "drafts": "draft_id",
        "feedback": "feedback_id", "policy_activations": "activation_id", "idempotency": "key", "jobs": "job_id", "document_blobs": "storage_key", "evidence_waivers": "waiver_id", "llm_budgets": "scope_key", "llm_calls": "call_id",
        "claim_evidence": "evidence_id", "claim_versions": "claim_id", "tool_calls": "call_id"}
A, B = "t_alpha", "t_beta"


def seed_row(table: str, tenant: str) -> dict:
    rid = tenant if table == "tenant" else f"{table}_{tenant}"
    row = {KEYS[table]: rid}
    if table in TENANT_TABLES:
        row["tenant_id"] = tenant
    if table == "llm_budgets":
        row.update(spent_usd=0, reserved_usd=0)
    if table == "document_blobs":
        row.update(seq=0, data=b"bytes")
    if table == "evidence_waivers":
        row["case_id"] = f"cases_{tenant}"
    if table == "cases":
        row["state"] = "NEW"
    if table == "claims":
        row["status"] = "TRUSTED"
    if table in ("claim_evidence", "claim_versions"):
        row["claim_id"] = f"claims_{tenant}"
    if table == "claim_versions":
        row.update(version=1, changed_at="t")
    if table == "tool_calls":
        row["run_id"] = f"agent_runs_{tenant}"
    return row


class DatabaseRequirements(unittest.TestCase):
    def test_production_configuration(self):
        def problems(**kw):
            return database_problems(Settings(app_env="prod", **kw))

        pg = "postgresql://app@db/vro"
        self.assertTrue(problems(database_url=""))
        self.assertTrue(problems(database_url="sqlite:///x.db"))
        self.assertTrue(problems(database_url=pg, pg_rls=False, database_url_admin="postgresql://adm@db/vro"))
        self.assertTrue(problems(database_url=pg, pg_rls=True, database_url_admin=""))
        self.assertTrue(problems(database_url=pg, pg_rls=True, database_url_admin=pg))
        self.assertEqual(problems(database_url=pg, pg_rls=True, database_url_admin="postgresql://adm@db/vro"), [])


@unittest.skipUnless(URL and store_pg.psycopg, "set VRO_TEST_DATABASE_URL to run")
class PgBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from psycopg.conninfo import make_conninfo
        set_now(FROZEN)
        tag = uuid.uuid4().hex[:8]
        cls.schema, cls.login = "vro_rls_" + tag, "vro_login_" + tag
        cls.owner = store_pg.PgStore(URL, schema=cls.schema, rls=True, embed_dim=512)
        cls.admin(f"CREATE ROLE {cls.login} LOGIN PASSWORD 'test-only-{tag}' IN ROLE vro_app")
        cls.app_url = make_conninfo(URL, user=cls.login, password=f"test-only-{tag}")
        cls.app = store_pg.PgStore(cls.app_url, schema=cls.schema, rls=True, embed_dim=512, admin_dsn=URL, migrate=False)

    @classmethod
    def tearDownClass(cls):
        set_now(None)
        cls.app.close()
        cls.owner.drop_schema()
        cls.owner.close()
        cls.admin(f"DROP ROLE {cls.login}")

    @classmethod
    def admin(cls, *statements: str) -> None:
        with store_pg.psycopg.connect(URL, autocommit=True, options=f"-c search_path={cls.schema},public") as c:
            for s in statements:
                c.execute(s)


class Preflight(PgBase):
    def broken(self, expected: str, break_sql: str, repair_sql: str):
        self.admin(break_sql)
        try:
            problems = self.app.preflight()
            self.assertTrue(any(expected in p for p in problems), f"{expected!r} not reported: {problems}")
        finally:
            self.admin(repair_sql)
        self.assertEqual(self.app.preflight(), [])

    def test_correct_installation_passes(self):
        self.assertEqual(self.app.preflight(), [])

    def test_owner_or_superuser_connection_fails(self):
        text = "; ".join(self.owner.preflight())
        self.assertIn("owns", text)

    def test_each_weakening_is_detected(self):
        s, u = self.schema, self.login
        self.broken("disabled on 'cases'", "ALTER TABLE cases DISABLE ROW LEVEL SECURITY", "ALTER TABLE cases ENABLE ROW LEVEL SECURITY")
        self.broken("missing or has the wrong command on 'drafts'", "ALTER POLICY tenant_isolation ON drafts RENAME TO other",
                    "ALTER POLICY other ON drafts RENAME TO tenant_isolation")
        self.broken("unexpected policy", "CREATE POLICY open_door ON claims FOR SELECT USING (true)", "DROP POLICY open_door ON claims")
        self.broken("does not restrict rows", "ALTER POLICY tenant_isolation ON findings USING (true)",
                    "ALTER POLICY tenant_isolation ON findings USING (tenant_id = current_setting('app.tenant_id', true))")
        self.broken("BYPASSRLS", f"ALTER ROLE {u} BYPASSRLS", f"ALTER ROLE {u} NOBYPASSRLS")
        self.broken("superuser", f"ALTER ROLE {u} SUPERUSER", f"ALTER ROLE {u} NOSUPERUSER")
        self.broken("BYPASSRLS", f"GRANT vro_system TO {u}", f"REVOKE vro_system FROM {u}")
        self.broken("not a member", f"REVOKE vro_app FROM {u}; GRANT USAGE ON SCHEMA {s} TO {u}; GRANT SELECT ON schema_migrations TO {u}",
                    f"GRANT vro_app TO {u}; REVOKE ALL ON schema_migrations FROM {u}; REVOKE ALL ON SCHEMA {s} FROM {u}")
        self.broken("may create objects", f"GRANT CREATE ON SCHEMA {s} TO {u}", f"REVOKE CREATE ON SCHEMA {s} FROM {u}")
        self.broken("TRUNCATE 'cases'", f"GRANT TRUNCATE ON cases TO {u}", f"REVOKE TRUNCATE ON cases FROM {u}")
        self.broken("UPDATE or DELETE audit_events", f"GRANT UPDATE ON audit_events TO {u}", f"REVOKE UPDATE ON audit_events FROM {u}")
        self.broken("privileged function", f"GRANT EXECUTE ON FUNCTION vro_audit_all() TO {u}", f"REVOKE EXECUTE ON FUNCTION vro_audit_all() FROM {u}")
        self.broken("unexpected relation", "CREATE TABLE stray(tenant_id text)", "DROP TABLE stray")
        self.broken("migrations not applied", "UPDATE schema_migrations SET version='x' WHERE version='0003_rls.sql'",
                    "UPDATE schema_migrations SET version='0003_rls.sql' WHERE version='x'")

    def test_production_start_fails_closed_on_a_weak_database_and_readiness_reports_drift(self):
        env = {"APP_ENV": "prod", "VRO_DEV_AUTH": "0", "OIDC_ISSUER": "https://idp.invalid/", "OIDC_AUDIENCE": "vro", "LLM_PROVIDER": "ollama",
               "WEBHOOK_SECRET_SANCTIONS": "s" * 32, "WEBHOOK_SECRET_PORTAL": "p" * 32, "VRO_PLATFORM_TENANT": "t_ops", "VRO_PG_RLS": "1", "VRO_MALWARE_SCANNER": "none",
               "VRO_PG_SCHEMA": self.schema, "VRO_DATABASE_URL": self.app_url, "VRO_DATABASE_URL_ADMIN": URL}
        self.admin("ALTER TABLE cases DISABLE ROW LEVEL SECURITY")
        try:
            with mock.patch.dict(os.environ, env), self.assertRaisesRegex(RuntimeError, "tenant isolation"):
                create_app()
        finally:
            self.admin("ALTER TABLE cases ENABLE ROW LEVEL SECURITY")
        with mock.patch.dict(os.environ, env), self.assertRaisesRegex(RuntimeError, "sanctions"):     # database accepted; next gate applies
            create_app()
        svc = Services(Settings(app_env="prod", llm_provider="rules", sanctions_profile="approved", job_embedded_workers=0), store=self.app)
        self.assertEqual(Client(build_app(svc)).get("/readyz").status_code, 200)
        self.admin("ALTER TABLE cases DISABLE ROW LEVEL SECURITY")
        try:
            self.assertEqual(Client(build_app(svc)).get("/readyz").status_code, 503)
        finally:
            self.admin("ALTER TABLE cases ENABLE ROW LEVEL SECURITY")


class Isolation(PgBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tables = [*TENANT_TABLES, *CHILD_TABLES]
        for tenant in (A, B):
            with cls.app.tenant_scope(tenant):
                for t in cls.tables:
                    cls.app.insert(t, seed_row(t, tenant))
                cls.app.audit(tenant, "u", "human", "SEED", "tenant", tenant, {})

    def test_every_protected_table_is_covered(self):
        self.assertEqual(set(self.tables) | {"audit_events"}, set(POLICIES))

    def test_reads_show_only_the_scoped_tenant(self):
        for tenant, other in ((A, B), (B, A)):
            with self.app.tenant_scope(tenant):
                for t in self.tables:
                    ids = {r[KEYS[t]] for r in self.app.query(f'SELECT * FROM "{t}"')}
                    self.assertEqual(ids, {seed_row(t, tenant)[KEYS[t]]}, t)
                    self.assertIsNone(self.app.get(t, KEYS[t], seed_row(t, other)[KEYS[t]]), t)
                self.assertEqual({r["tenant_id"] for r in self.app.query("SELECT * FROM audit_events")}, {tenant})

    def test_no_tenant_context_returns_nothing(self):
        for scope in (None, "", "t_unknown"):
            with self.app.tenant_scope(scope):
                for t in [*self.tables, "audit_events"]:
                    self.assertEqual(self.app.query(f'SELECT * FROM "{t}"'), [], t)

    def test_cannot_insert_rows_for_or_under_another_tenant(self):
        for t in self.tables:
            row = seed_row(t, B)
            row[KEYS[t]] = row[KEYS[t]] + "_forged" if t != "claim_versions" else row[KEYS[t]]
            if t == "claim_versions":
                row["version"] = 99
            with self.app.tenant_scope(A), self.assertRaises(store_pg.psycopg.errors.InsufficientPrivilege, msg=t):
                self.app.insert(t, row)
        with self.app.tenant_scope(A), self.assertRaises(store_pg.psycopg.errors.InsufficientPrivilege):
            self.app.audit(B, "intruder", "human", "FORGED", "tenant", B, {})

    def test_cannot_update_delete_or_steal_another_tenants_rows(self):
        for t in self.tables:
            col, key = KEYS[t], seed_row(t, B)[KEYS[t]]
            with self.app.tenant_scope(A):
                if t != "llm_calls":                         # append-only for the application role: no UPDATE at all
                    self.app.update(t, col, key, {col: key + "_x"})
                if t not in ("llm_calls", "llm_budgets"):
                    self.app.execute(f'DELETE FROM "{t}" WHERE "{col}"=?', (key,))
            with self.app.tenant_scope(B):
                self.assertIsNotNone(self.app.get(t, col, key), t)
        for t in (x for x in TENANT_TABLES if x != "llm_calls"):     # nor give away its own row to another tenant
            with self.app.tenant_scope(A), self.assertRaises(store_pg.psycopg.errors.InsufficientPrivilege, msg=t):
                self.app.update(t, KEYS[t], seed_row(t, A)[KEYS[t]], {"tenant_id": B})
        for sql in ("UPDATE audit_events SET actor='x'", "DELETE FROM audit_events", "TRUNCATE cases", "SELECT * FROM vro_audit_all()",
                    "ALTER TABLE cases DISABLE ROW LEVEL SECURITY"):
            with self.app.tenant_scope(A), self.assertRaises(store_pg.psycopg.errors.InsufficientPrivilege, msg=sql):
                self.app.execute(sql)

    def test_audit_chain_still_verifies(self):
        self.assertTrue(self.app.verify_audit_chain()["ok"])


class ApiRoutesUnderRls(PgBase):
    def test_two_tenants_over_http(self):
        svc = Services(Settings(llm_provider="rules", app_env="test", job_embedded_workers=0), store=self.app)
        c, wf = Client(build_app(svc)), Workflow(svc)
        intake, _, docs = load("clean_t2")
        cases = {}
        for tenant in (A, B):
            with self.app.tenant_scope(tenant):
                cid = wf.create_case(Actor("s", "sponsor", tenant), intake)["case_id"]
                for name, data in docs.items():
                    wf.upload_document(Actor("a", "analyst", tenant), cid, name, data)
                cases[tenant] = cid
        a, b = f"dev.u.analyst.{A}", cases[B]
        self.assertEqual([x["case_id"] for x in c.get("/v1/cases", token=a).json()["cases"]], [cases[A]])
        self.assertEqual(c.get(f"/v1/cases/{cases[A]}", token=a).status_code, 200)
        for suffix in ("", "/claims", "/packet", "/audit"):
            self.assertEqual(c.get(f"/v1/cases/{b}{suffix}", token=a).status_code, 404, suffix)
        self.assertEqual(c.post(f"/v1/cases/{b}/documents", json_body={"filename": "x.txt", "content_base64": "aGk="}, token=a).status_code, 404)
        self.assertEqual(c.post(f"/v1/cases/{b}/actions/advance", json_body={}, token=a).status_code, 404)
        export = c.get("/v1/audit/export", token=f"dev.u.auditor.{A}").json()
        self.assertEqual({e["tenant_id"] for e in export["events"]}, {A})
        self.assertTrue(export["chain"]["ok"])


if __name__ == "__main__":
    unittest.main()
