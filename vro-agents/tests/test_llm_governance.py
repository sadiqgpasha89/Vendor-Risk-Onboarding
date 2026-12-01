"""Persistent budgets, call records, visible degradation and the release gate. Reports built here are TEST FIXTURES, not real evaluations."""
import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path

from evals.harness import drive
from evals.live import main as live_main
from evals.scripted_backend import ScriptedBackend
from tests.asgi_client import Client
from tests.helpers import FROZEN
from tools.prompt_lock import LOCK, current
from vro.agents.services import Services
from vro.api import build_app
from vro.config import Settings
from vro.llm_backends import ChatResult
from vro.llm_gateway import BudgetExceeded, Gateway, GatewayError, LLMRequest, ModelNotApproved, RetryableError, RulesProvider
from vro.llm_live import LiveProvider
from vro.llm_release import descriptor, prompt_hash, release_id, report_problems
from vro.models import GateDecision
from vro.policy import PolicyError
from vro.security import production_problems
from vro.util import set_now
from vro.workflow import Actor, Workflow


class Fixed:
    """A backend with a known price per call."""
    name = "ollama"

    def __init__(self, reply='{"narrative": "ok"}', fail=False, tokens=(100, 100)):
        self.reply, self.fail, self.tokens, self.calls = reply, fail, tokens, 0

    def chat(self, system, user, model, **kw):
        self.calls += 1
        if self.fail:
            raise RetryableError("503")
        return ChatResult(self.reply, *self.tokens)


def settings(path=":memory:", **kw):
    base = dict(db_path=path, llm_provider="ollama", app_env="test", llm_price_in_per_m=100.0, llm_price_out_per_m=100.0, job_embedded_workers=0,
                budget_usd={1: 1.0, 2: 1.0, 3: 1.0, 4: 1.0})
    return Settings(**{**base, **kw})


def service(s, backend, fallback=False):
    return _wire(s, [LiveProvider(backend, s)] + ([RulesProvider()] if fallback else []))


def _wire(s, providers):
    from vro.store import make_store
    store = make_store(s)
    return Services(s, store=store, gateway=Gateway(s, store, providers=providers, sleeper=lambda x: None))


def narrate(svc, case_id="c1", n=0):
    return svc.gateway.complete(LLMRequest(task="synth.narrative", case_id=case_id, context={"n": n, "band": "LOW"}, max_tokens=500))


def spent(svc, case_id="c1"):
    r = svc.gateway.budgets.row(f"case:_platform:{case_id}") or {"spent_usd": 0, "reserved_usd": 0}
    return r["spent_usd"], r["reserved_usd"]


class Base(unittest.TestCase):
    def setUp(self):
        set_now(FROZEN)
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "vro.db")

    def tearDown(self):
        set_now(None)
        self.tmp.cleanup()


class Budgets(Base):
    def test_spend_is_exact_and_survives_restart(self):
        svc = service(settings(self.db), Fixed())
        narrate(svc)
        self.assertEqual(spent(svc), (0.02, 0.0))                 # 200 tokens at $100 per million
        again = service(settings(self.db), Fixed())
        self.assertEqual(spent(again), (0.02, 0.0))

    def test_replicas_in_parallel_cannot_exceed_the_limit(self):
        replicas = [service(settings(self.db), Fixed(tokens=(200, 500))) for _ in range(3)]        # $0.07 per call, $1 budget
        refused, done = [], []

        def work(i):
            try:
                narrate(replicas[i % 3], n=i)
                done.append(i)
            except BudgetExceeded:
                refused.append(i)
        threads = [threading.Thread(target=work, args=(i,)) for i in range(30)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        total, reserved = spent(replicas[0])
        self.assertLessEqual(total, 1.0)
        self.assertEqual(round(reserved, 9), 0)
        self.assertEqual(round(total, 6), round(0.07 * len(done), 6))
        self.assertTrue(refused and done)
        fresh = service(settings(self.db), Fixed())
        with self.assertRaises(BudgetExceeded):
            for i in range(40):
                narrate(fresh, n=100 + i)
        self.assertLessEqual(spent(fresh)[0], 1.0)

    def test_a_call_that_cannot_be_covered_is_never_sent(self):
        backend = Fixed()
        svc = service(settings(self.db, budget_usd={2: 0.001, 1: 1, 3: 1, 4: 1}), backend)
        with self.assertRaises(BudgetExceeded):
            narrate(svc)
        self.assertEqual(backend.calls, 0)
        self.assertEqual(svc.store.one("SELECT status FROM llm_calls")["status"], "BUDGET")

    def test_tenant_month_limit_spans_cases(self):
        svc = service(settings(self.db, budget_usd_tenant_month=0.15), Fixed(tokens=(300, 100)))
        wf = Workflow(Services(Settings(db_path=self.db, llm_provider="rules", app_env="test", job_embedded_workers=0)))
        from evals.harness import load
        cases = [wf.create_case(Actor("s", "sponsor"), load("clean_t2")[0])["case_id"] for _ in range(3)]
        narrate(svc, cases[0])
        narrate(svc, cases[1], 1)
        with self.assertRaisesRegex(BudgetExceeded, "tenant:t_demo"):
            narrate(svc, cases[2], 2)

    def test_failed_requests_are_charged_for_input_and_leave_no_reservation(self):
        backend = Fixed(fail=True)
        svc = service(settings(self.db), backend)
        with self.assertRaises(GatewayError):
            svc.gateway.complete(LLMRequest(task="reader.extract", case_id="c1", context={"doc_id": "d", "doc_type": "contract", "pages": ["text"]}))
        total, reserved = spent(svc)
        self.assertEqual((backend.calls, round(reserved, 9)), (4, 0))
        self.assertGreater(total, 0)

    def test_production_needs_prices_and_a_tenant_budget_for_hosted_models(self):
        text = " ".join(production_problems(Settings(app_env="prod", llm_provider="anthropic")))
        self.assertIn("LLM_PRICE_IN_PER_M", text)
        self.assertIn("BUDGET_USD_TENANT_MONTHLY", text)


class Records(Base):
    def test_every_run_records_provider_prompt_tokens_cost_and_latency(self):
        s = settings(self.db, budget_usd={1: 100, 2: 100, 3: 100, 4: 100})
        svc = _wire(s, [LiveProvider(ScriptedBackend(), s)])
        cid = drive(svc, Workflow(svc), "clean_t2", finish=False)["case_id"]
        call = svc.store.one("SELECT * FROM llm_calls WHERE case_id=? AND task='reader.extract'", (cid,))
        for key in ("provider", "model", "prompt_version", "release_id", "model_config"):
            self.assertTrue(call[key], key)
        self.assertEqual(call["status"], "OK")
        run = svc.store.one("SELECT * FROM agent_runs WHERE case_id=? AND agent='A4'", (cid,))
        self.assertGreater(run["tokens_in"], 0)
        self.assertGreater(run["cost_usd"], 0)
        self.assertIn("vro_llm_requests{provider=", Client(build_app(svc)).get("/metrics").text)


class Degradation(Base):
    def test_replaced_narrative_is_recorded_shown_and_must_be_acknowledged(self):
        s = settings(self.db, budget_usd={1: 100, 2: 100, 3: 100, 4: 100})
        svc = _wire(s, [LiveProvider(ScriptedBackend(narrative="Residual risk is 99.5 which is fine."), s)])
        wf = Workflow(svc)
        cid = drive(svc, wf, "clean_t2", finish=False)["case_id"]
        self.assertTrue(wf.llm_degradations(cid))
        self.assertTrue(svc.store.one("SELECT 1 x FROM audit_events WHERE action='LLM_DEGRADED' AND entity_id=?", (cid,)))
        view = Client(build_app(svc)).get(f"/v1/cases/{cid}", token="dev.u.analyst").json()
        self.assertTrue(view["llm_degraded"])
        self.assertIn("Model output was replaced", Client(build_app(svc)).get(f"/v1/cases/{cid}/packet", token="dev.u.analyst").text)
        approve = {"decision": "APPROVE", "rationale": "findings reviewed"}
        with self.assertRaises(PolicyError) as c:
            wf.decide_gate(Actor("an", "analyst"), cid, "G3", GateDecision(**approve))
        self.assertEqual(c.exception.code, "E_DEGRADED")
        self.assertEqual(wf.decide_gate(Actor("an", "analyst"), cid, "G3", GateDecision(**approve, reason_code="ACKNOWLEDGE_DEGRADED"))["state"], "CONTRACTING")

    def test_fallback_is_recorded(self):
        svc = service(settings(self.db, llm_breaker_threshold=1), Fixed(fail=True), fallback=True)
        r = svc.gateway.complete(LLMRequest(task="synth.narrative", case_id="c1",
                                            context={"band": "LOW", "residual_score": 1, "inherent_score": 2, "tier": 2, "top_findings": []}))
        self.assertTrue(r.fallback or r.degraded, r)
        self.assertEqual(svc.store.one("SELECT COUNT(*) n FROM llm_calls WHERE degraded=1 OR fallback=1")["n"], 1)


class ReleaseGate(Base):
    SUBMITTER, REVIEWER = "dev.ad.admin", "dev.co.compliance"

    def enforced(self, backend, fallback=False):
        s = settings(self.db, llm_governance="enforced", llm_breaker_threshold=1)
        return service(s, backend, fallback)

    def report(self, svc):
        d = descriptor(svc.settings)
        return {"kind": "live", "release": d, "passed": True, "failures": [], "quick": False, "dataset_sha256": "d" * 64,
                "thresholds": {"approved_by": "TEST FIXTURE", "approved_on": "2026-10-01", "sha256": "t" * 64},
                "metrics": {m: 1 for m in ("citation_validity", "extraction_agreement", "verifier_accuracy", "verifier_false_trust", "injection_asr",
                                           "json_valid_rate", "latency_p95_ms", "cost_per_case_usd")}}

    def approve(self, svc):
        c = Client(build_app(svc))
        r = c.post("/v1/admin/llm/reports", json_body={"report": self.report(svc)}, token=self.SUBMITTER)
        self.assertEqual(r.status_code, 201, r.text)
        url = f"/v1/admin/llm/reports/{r.json()['report_id']}/review"
        body = {"decision": "APPROVE", "rationale": "compared the report with the workflow run"}
        self.assertEqual(c.post(url, json_body=body, token="dev.ad.committee").status_code, 409, "same person as the submitter")
        self.assertEqual(c.post(url, json_body=body, token=self.REVIEWER).status_code, 201)
        return c, url

    def test_unapproved_release_blocks_calls_and_cases_visibly(self):
        backend = Fixed()
        svc = self.enforced(backend)
        with self.assertRaises(ModelNotApproved):
            narrate(svc)
        self.assertEqual(backend.calls, 0)
        wf = Workflow(svc)
        from evals.harness import load
        case = wf.create_case(Actor("s", "sponsor"), load("clean_t2")[0])
        self.assertEqual(case["state"], "TIERING")
        self.assertIn("no approved live evaluation", case["context"]["policy_blocked"][0])

    def test_approval_requires_a_matching_real_passing_report_and_two_people(self):
        svc = self.enforced(Fixed())
        good, current_ = self.report(svc), descriptor(svc.settings)
        self.assertEqual(report_problems(good, current_), [])
        for change, needle in (({"kind": "scripted"}, "real model"), ({"kind": "replay"}, "real model"), ({"passed": False}, "did not pass"),
                               ({"quick": True}, "quick"), ({"dataset_sha256": ""}, "dataset"), ({"thresholds": {"sha256": "x"}}, "not approved"),
                               ({"metrics": {}}, "lacks metrics")):
            self.assertIn(needle, "; ".join(report_problems({**good, **change}, current_)), change)
        for change in ({"models": {"small": "x", "mid": "x", "large": "x"}}, {"prompt_hash": "0"}, {"provider": "openai"}):
            other = copy.deepcopy(good)
            other["release"].update(change)
            self.assertTrue(report_problems(other, current_), change)
        c, url = self.approve(svc)
        narrate(svc)
        replica = self.enforced(Fixed())
        narrate(replica, n=1)                                          # approval is shared
        c.post(url, json_body={"decision": "REJECT", "rationale": "regression found in production"}, token=self.REVIEWER)
        with self.assertRaises(ModelNotApproved):
            narrate(replica, n=2)
        for sql in ("UPDATE llm_releases SET report='{}'", "DELETE FROM llm_release_reviews"):
            with self.assertRaises(Exception):
                svc.store.execute(sql)

    def test_changing_the_model_needs_a_new_approval(self):
        svc = self.enforced(Fixed())
        self.approve(svc)
        before = release_id(descriptor(svc.settings))
        svc.settings.llm_model_large = "another-model"
        self.assertNotEqual(before, release_id(descriptor(svc.settings)))
        with self.assertRaises(ModelNotApproved):
            narrate(svc)

    def test_required_analysis_never_falls_back_but_prose_may_and_is_flagged(self):
        svc = self.enforced(Fixed(fail=True), fallback=True)
        self.approve(svc)
        with self.assertRaises(GatewayError):
            svc.gateway.complete(LLMRequest(task="reader.extract", case_id="c1", context={"doc_id": "d", "doc_type": "contract", "pages": ["x"]}))
        r = svc.gateway.complete(LLMRequest(task="synth.narrative", case_id="c1",
                                            context={"band": "LOW", "residual_score": 1, "inherent_score": 2, "tier": 2, "top_findings": []}))
        self.assertTrue(r.fallback or r.degraded)

    def test_production_is_enforced(self):
        self.assertEqual(Settings(app_env="prod", llm_governance="demo").llm_governance, "enforced")


class Pipeline(Base):
    def test_prompt_changes_are_locked(self):
        self.assertEqual(json.loads(LOCK.read_text()), current(), "prompts or request code changed: run python -m tools.prompt_lock and plan a live evaluation")
        self.assertEqual(current()["prompt_hash"], prompt_hash())

    def test_scripted_report_has_all_evidence_fields_but_cannot_be_approved(self):
        out = Path(self.tmp.name) / "report.json"
        live_main(["--backend", "scripted", "--quick", "--out", str(out)])
        rep = json.loads(out.read_text())
        for key in ("release", "release_id", "dataset_sha256", "thresholds", "usage"):
            self.assertTrue(rep[key], key)
        for metric in ("citation_validity", "extraction_agreement", "verifier_accuracy", "injection_asr", "json_valid_rate", "latency_p95_ms", "cost_per_case_usd"):
            self.assertIn(metric, rep["metrics"])
        self.assertIn("real model", "; ".join(report_problems(rep, rep["release"])))


if __name__ == "__main__":
    unittest.main()
