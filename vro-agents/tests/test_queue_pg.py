"""API replicas and worker PROCESSES sharing one PostgreSQL (with row-level security): single execution, SIGKILL recovery, graceful shutdown."""
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path

from evals.harness import load
from tests.asgi_client import Client
from tests.test_pg_rls import URL, PgBase
from vro import store_pg
from vro.agents.services import Services
from vro.api import build_app
from vro.config import Settings

APP = Path(__file__).resolve().parent.parent
STAGES = ("INTAKE_REVIEW", "SCREENING", "TIERING", "DUE_DILIGENCE", "ASSESSMENT", "VERIFICATION", "HUMAN_REVIEW")


@unittest.skipUnless(URL and store_pg.psycopg, "set VRO_TEST_DATABASE_URL to run")
class Processes(PgBase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.procs: list[subprocess.Popen] = []
        self.replicas = []
        for _ in range(2):                                           # two API replicas with their own connection pools
            store = store_pg.PgStore(self.app_url, schema=self.schema, rls=True, embed_dim=512, admin_dsn=URL, migrate=False)
            settings = Settings(llm_provider="rules", app_env="test", job_mode="queue", job_embedded_workers=0)
            self.replicas.append((store, Client(build_app(Services(settings, store=store)))))

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait(10)
        for store, _ in self.replicas:
            store.close()
        self.admin("DELETE FROM jobs")
        self.tmp.cleanup()

    def spawn(self, **extra) -> subprocess.Popen:
        env = {**os.environ, "APP_ENV": "test", "LLM_PROVIDER": "rules", "VRO_DATABASE_URL": self.app_url, "VRO_DATABASE_URL_ADMIN": URL,
               "VRO_PG_RLS": "1", "VRO_PG_SCHEMA": self.schema, "JOB_LEASE_S": "2", "JOB_BACKOFF_S": "0.2", "JOB_WORKERS": "2",
               "VRO_WORKER_ALIVE_FILE": str(Path(self.tmp.name) / f"alive{len(self.procs)}"), **extra}
        log = (Path(self.tmp.name) / f"worker{len(self.procs)}.log").open("w")
        p = subprocess.Popen([sys.executable, "-W", "ignore", "-m", "tests.pg_worker"], cwd=APP, env=env, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        self.procs.append(p)
        return p

    def logs(self) -> str:
        return "\n".join(p.read_text()[-2000:] for p in Path(self.tmp.name).glob("worker*.log"))

    def until(self, condition, what: str, timeout: float = 40):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if value := condition():
                return value
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}\n{self.logs()}")

    def rows(self, tenant: str, sql: str, params=()):
        store = self.replicas[0][0]
        with store.tenant_scope(tenant):
            return store.query(sql, params)

    def state(self, tenant, cid):
        return self.rows(tenant, "SELECT state FROM cases WHERE case_id=?", (cid,))[0]["state"]

    def idle(self, tenant):
        return not self.rows(tenant, "SELECT 1 x FROM jobs WHERE status IN ('QUEUED','RUNNING')")

    def new_case(self, tenant, upload=True):
        api = self.replicas[0][1]
        intake, _, docs = load("clean_t2")
        r = api.post("/v1/cases", json_body=intake, token=f"dev.s.sponsor.{tenant}")
        self.assertEqual(r.status_code, 201, r.text)
        cid = r.json()["case_id"]
        if upload:
            import base64
            for name, data in docs.items():
                body = {"filename": name, "content_base64": base64.b64encode(data).decode()}
                self.assertEqual(self.replicas[1][1].post(f"/v1/cases/{cid}/documents", json_body=body, token=f"dev.a.analyst.{tenant}").status_code, 202)
        return cid

    def confirm_tier(self, tenant, cid):
        r = self.replicas[1][1].post(f"/v1/cases/{cid}/gates/G2", json_body={"decision": "CONFIRM", "rationale": "agree with the proposed tier"},
                                     token=f"dev.sr.senior_analyst.{tenant}")
        self.assertEqual(r.status_code, 200, r.text)

    def assert_no_duplicates(self, tenant, cid):
        moves = Counter((e["payload"] if isinstance(e["payload"], str) else str(e["payload"])) for e in
                        self.rows(tenant, "SELECT payload FROM audit_events WHERE entity_id=? AND action='STATE_CHANGE'", (cid,)))
        self.assertEqual([k for k, n in moves.items() if n > 1], [])
        for sql in ("SELECT gate k, COUNT(*) n FROM gate_tasks WHERE case_id=? GROUP BY gate HAVING COUNT(*)>1",
                    "SELECT gate k, COUNT(*) n FROM approvals WHERE case_id=? GROUP BY gate HAVING COUNT(*)>1",
                    "SELECT to_role || text k, COUNT(*) n FROM questions WHERE case_id=? GROUP BY to_role, text HAVING COUNT(*)>1",
                    "SELECT subject || predicate k, COUNT(*) n FROM claims WHERE case_id=? AND status IN ('TRUSTED','UNTRUSTED') GROUP BY subject, predicate, CAST(object AS TEXT) HAVING COUNT(*)>1",
                    "SELECT kind || body k, COUNT(*) n FROM drafts WHERE case_id=? GROUP BY kind, body HAVING COUNT(*)>1"):
            self.assertEqual(self.rows(tenant, sql, (cid,)), [], sql)
        self.assertEqual(len(self.rows(tenant, "SELECT 1 x FROM assessments WHERE case_id=?", (cid,))), 1)

    def test_killing_a_worker_in_each_stage_recovers_without_duplicates(self):
        for n, stage in enumerate(STAGES):
            with self.subTest(stage=stage):
                tenant, marker = f"t_kill{n}", Path(self.tmp.name) / f"stall_{stage}"
                victim = self.spawn(VRO_TEST_STALL_BEFORE=stage, VRO_TEST_STALL_FILE=str(marker))
                # documents first would need the case past intake: create, then let the doomed worker run into the stall
                cid = self.new_case(tenant, upload=stage in ("ASSESSMENT", "VERIFICATION", "HUMAN_REVIEW", "DUE_DILIGENCE"))
                if stage in ("DUE_DILIGENCE", "ASSESSMENT", "VERIFICATION", "HUMAN_REVIEW"):
                    self.until(lambda: self.state(tenant, cid) == "TIERING" and self.idle(tenant), "tier gate")
                    self.confirm_tier(tenant, cid)
                self.until(marker.exists, f"worker to reach {stage}")
                victim.send_signal(signal.SIGKILL)
                victim.wait(10)
                self.assertTrue(self.rows(tenant, "SELECT 1 x FROM jobs WHERE status='RUNNING'"), "the dead worker still holds the job")
                rescuer = self.spawn()
                if stage in ("INTAKE_REVIEW", "SCREENING", "TIERING"):
                    self.until(lambda: self.state(tenant, cid) in ("TIERING", "DUE_DILIGENCE") and self.idle(tenant), "recovery")
                    self.new_documents(tenant, cid)
                    self.until(lambda: self.idle(tenant), "documents")
                    self.confirm_tier(tenant, cid)
                self.until(lambda: self.state(tenant, cid) == "HUMAN_REVIEW" and self.idle(tenant), f"completion after kill at {stage}")
                self.assertTrue(self.rows(tenant, "SELECT 1 x FROM jobs WHERE status='DONE' AND attempts>1"), "completed by a second attempt")
                self.assert_no_duplicates(tenant, cid)
                self.assertTrue(self.replicas[0][0].verify_audit_chain()["ok"])
                rescuer.terminate()
                self.assertEqual(rescuer.wait(20), 0, self.logs())

    def new_documents(self, tenant, cid):
        import base64
        for name, data in load("clean_t2")[2].items():
            body = {"filename": name, "content_base64": base64.b64encode(data).decode()}
            self.assertEqual(self.replicas[1][1].post(f"/v1/cases/{cid}/documents", json_body=body, token=f"dev.a.analyst.{tenant}").status_code, 202)

    def test_replicas_and_workers_run_one_execution_per_case(self):
        tenant = "t_many"
        cid = self.new_case(tenant)
        ids, errors = [], []

        def submit(i):
            r = self.replicas[i % 2][1].post(f"/v1/cases/{cid}/actions/advance?async=1", json_body={}, token=f"dev.a.analyst.{tenant}")
            (ids if r.status_code == 202 else errors).append(r.json().get("job_id", r.text))
        threads = [threading.Thread(target=submit, args=(i,)) for i in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((errors, len(set(ids))), ([], 1))
        self.assertEqual(len(self.rows(tenant, "SELECT 1 x FROM jobs WHERE case_id=? AND kind='advance'", (cid,))), 1)
        for _ in range(3):
            self.spawn()
        self.until(lambda: self.state(tenant, cid) == "TIERING" and self.idle(tenant), "completion")
        self.confirm_tier(tenant, cid)
        self.until(lambda: self.state(tenant, cid) == "HUMAN_REVIEW" and self.idle(tenant), "review")
        self.assert_no_duplicates(tenant, cid)
        metrics = self.replicas[0][1].get("/metrics").text
        for name in ('vro_jobs{status="QUEUED"} 0', f'vro_jobs_tenant{{tenant="{tenant}",status="DONE"}}', "vro_job_retries_total",
                     "vro_job_oldest_queued_age_seconds"):
            self.assertIn(name, metrics)

    def test_sigterm_hands_a_running_job_to_another_worker(self):
        tenant, marker = "t_term", Path(self.tmp.name) / "stall"
        p = self.spawn(VRO_TEST_STALL_BEFORE="INTAKE_REVIEW", VRO_TEST_STALL_FILE=str(marker), JOB_DRAIN_S="1", JOB_LEASE_S="300")
        cid = self.new_case(tenant, upload=False)
        self.until(marker.exists, "job start")
        p.terminate()
        self.assertEqual(p.wait(20), 0, self.logs())
        job = self.rows(tenant, "SELECT * FROM jobs WHERE case_id=?", (cid,))[0]
        self.assertEqual((job["status"], job["attempts"]), ("QUEUED", 0))
        self.spawn()                                      # picks it up at once, without waiting for the 300 s lease
        self.until(lambda: self.state(tenant, cid) == "TIERING" and self.idle(tenant), "completion", timeout=20)


if __name__ == "__main__":
    unittest.main()
