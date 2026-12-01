"""Authorization and tenant isolation over HTTP: every route, every role, and a second tenant."""
import importlib.util
import re
import unittest
from pathlib import Path

from evals.harness import drive, load
from tests.test_api import AN, SP, SR, ApiBase
from vro.api import ANY_GATE, AUTHZ
from vro.models import GateDecision
from vro.policy import PolicyError
from vro.workflow import Actor, NotFound
from tests.test_deployment import IN_REPO, REPO

PUBLIC = {("GET", "/healthz"), ("GET", "/readyz"), ("GET", "/metrics")}
SIGNED = {("POST", "/v1/webhooks/{source}")}
ROLES = ("sponsor", "analyst", "senior_analyst", "aml", "infosec", "legal", "manager", "senior_risk", "committee", "head_tprm", "admin", "auditor", "compliance")


class Matrix(ApiBase):
    def test_every_route_is_public_signed_or_authorised(self):
        actual = {(m, r.path) for r in self.app.routes if hasattr(r, "methods") and r.methods for m in r.methods - {"HEAD"}}
        self.assertEqual(actual, PUBLIC | SIGNED | {(m, p) for m, p, _, _ in AUTHZ})
        for *_, perms in AUTHZ:
            self.assertTrue(perms)

    def test_roles_without_permission_get_403_everywhere(self):
        policy, denied = self.svc.policy, 0
        self.svc.settings.rate_limit_auth_fail_rpm = self.svc.settings.rate_limit_write_rpm = 0       # 0 = unlimited
        for method, path, name, perms in AUTHZ:
            url = re.sub(r"\{\w+\}", "x", path)
            for role in ROLES:
                allowed = policy.decides_any_gate(role) if perms == ANY_GATE else any(policy.role_can(role, p) for p in perms)
                r = self.c.request(method, url, token=f"dev.u_{role}.{role}", json_body={} if method == "POST" else None)
                if allowed:
                    self.assertNotEqual((r.status_code, r.json() and r.json().get("error", {}).get("message", "")[:6]), (403, "role '"), f"{role} {method} {path}")
                else:
                    denied += 1
                    self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "E_ROLE"), f"{role} {method} {path}: {r.text}")
            self.assertEqual(self.c.request(method, url).status_code, 401, path)
        self.assertGreater(denied, 150)

    def test_each_gate_and_action_refuses_the_wrong_role(self):
        cid, _ = self.new_case()
        body = {"decision": "APPROVE", "rationale": "attempt by the wrong role", "expires_at": "2026-11-01"}
        for gate, token in (("G0", "dev.u.aml"), ("G2", AN), ("G3", "dev.u.manager"), ("G4", AN), ("GX", "dev.u.committee")):
            r = self.c.post(f"/v1/cases/{cid}/gates/{gate}", json_body=body, token=token)
            self.assertIn(r.status_code, (403, 409), f"{gate} {r.text}")
        for action, token in (("advance", "dev.u.legal"), ("proceed-with-gaps", "dev.u.legal"), ("hold", "dev.u.infosec"), ("resume", "dev.u.legal"),
                              ("material-change", "dev.u.committee"), ("contracting-complete", "dev.u.infosec")):
            r = self.c.post(f"/v1/cases/{cid}/actions/{action}", json_body={}, token=token)
            self.assertEqual(r.status_code, 403, f"{action} {r.text}")

    def test_idempotency_replay_is_per_user_and_never_skips_authorization(self):
        cid, docs = self.new_case()
        for n, b in docs.items():
            self.upload(cid, n, b)
        body = {"decision": "CONFIRM", "rationale": "agree with the tier"}
        h = {"Idempotency-Key": "k1"}
        self.assertEqual(self.c.post(f"/v1/cases/{cid}/gates/G2", json_body=body, token=SR, headers=h).status_code, 200)
        r = self.c.post(f"/v1/cases/{cid}/gates/G2", json_body=body, token="dev.u_other.analyst", headers=h)
        self.assertNotIn("idempotent-replay", r.headers)
        self.assertEqual(r.status_code, 409)


class Documentation(ApiBase):
    def test_access_control_doc_matches_the_policy(self):
        doc = (Path(__file__).resolve().parent.parent / "docs/ACCESS_CONTROL.md").read_text()
        for role, spec in self.svc.policy.gates["roles"].items():
            self.assertIn(f"| `{role}` | {', '.join('`' + c + '`' for c in spec['can'])} |", doc)


class SponsorsSeeOnlyTheirOwnCases(ApiBase):
    def test_own_cases_only(self):
        mine, _ = self.new_case(token=SP)
        theirs, _ = self.new_case(token="dev.u_sp2.sponsor")
        self.assertEqual([c["case_id"] for c in self.c.get("/v1/cases", token=SP).json()["cases"]], [mine])
        self.assertEqual(self.c.get(f"/v1/cases/{mine}", token=SP).status_code, 200)
        for suffix in ("", "/claims", "/packet", "/audit"):
            self.assertEqual(self.c.get(f"/v1/cases/{theirs}{suffix}", token=SP).status_code, 404, suffix)
        self.assertEqual(self.c.get("/v1/kpis", token=SP).status_code, 403)


class CrossTenant(ApiBase):
    embedded_workers = 1

    def test_another_tenant_cannot_read_modify_upload_launch_or_export(self):
        cid, docs = self.new_case()
        for n, b in docs.items():
            self.upload(cid, n, b)
        view = self.c.get(f"/v1/cases/{cid}", token=AN).json()
        did, vid = view["documents"][0]["doc_id"], view["case"]["vendor_id"]
        job = self.c.post(f"/v1/cases/{cid}/actions/advance?async=1", json_body={}, token=AN).json()["job_id"]
        self.wait_for_job(job)                                  # let the background job finish before counting audit events

        def other(role):
            return f"dev.u_{role}.{role}.t_other"

        gets = [(f"/v1/cases/{cid}", "analyst"), (f"/v1/cases/{cid}/documents/{did}", "analyst"), (f"/v1/cases/{cid}/claims", "analyst"),
                (f"/v1/cases/{cid}/packet", "analyst"), (f"/v1/cases/{cid}/audit", "auditor"), (f"/v1/vendors/{vid}/timeline", "analyst"),
                (f"/v1/jobs/{job}", "analyst")]
        for url, role in gets:
            self.assertEqual(self.c.get(url, token=other(role)).status_code, 404, url)
        gate = {"decision": "CONFIRM", "rationale": "cross tenant attempt"}
        posts = [("documents", "analyst", {"filename": "a.txt", "content_base64": "aGVsbG8="}), ("gates/G2", "senior_analyst", gate),
                 ("screening/x", "aml", {"decision": "CLEAR", "rationale": "cross tenant attempt"}),
                 ("findings/x/disposition", "analyst", {"action": "REMEDIATED", "rationale": "cross tenant attempt"}),
                 ("findings/x/dispute", "analyst", {"reason": "cross tenant attempt"}), ("questions/x/answer", "analyst", {"answer": "x"})]
        posts += [(f"actions/{a}", "senior_analyst", {}) for a in ("advance", "hold", "resume", "material-change", "proceed-with-gaps", "contracting-complete")]
        posts += [("actions/advance?async=1", "analyst", {})]
        before = self.svc.store.one("SELECT COUNT(*) n FROM audit_events WHERE tenant_id='t_demo'")["n"]
        for suffix, role, body in posts:
            r = self.c.post(f"/v1/cases/{cid}/{suffix}", json_body=body, token=other(role))
            self.assertEqual(r.status_code, 404, f"{suffix}: {r.text}")
        self.assertEqual(self.svc.store.one("SELECT COUNT(*) n FROM audit_events WHERE tenant_id='t_demo'")["n"], before)
        export = self.c.get("/v1/audit/export", token=other("auditor")).json()["events"]
        self.assertEqual({e["tenant_id"] for e in export} - {"t_other"}, set())
        self.assertEqual(self.c.get("/v1/kpis", token=other("analyst")).json()["cases_by_state"], {})

    def test_g0_cannot_link_a_case_to_another_tenants_vendor(self):
        victim, _ = self.new_case()
        stolen = self.wf.case(victim)["vendor_id"]
        other_sp, other_an = Actor("s", "sponsor", "t_other"), Actor("a", "analyst", "t_other")
        intake = load("clean_t2")[0]
        mine = self.wf.create_case(other_sp, intake)["case_id"]
        self.svc.store.update("cases", "case_id", mine, {"state": "INTAKE_REVIEW"})
        self.wf._open_task(self.wf.case(mine), "G0", {})
        with self.assertRaises(NotFound):
            self.wf.decide_gate(other_an, mine, "G0", GateDecision(decision="CONFIRM", subject=stolen, rationale="link to a foreign vendor"))
        self.assertNotEqual(self.wf.case(mine)["vendor_id"], stolen)

    def test_platform_wide_actions_are_reserved_for_the_operator_tenant(self):
        foreign = "dev.u_ad.admin.t_other"
        for url, body in (("/v1/admin/kill-switch", {"on": True}), ("/v1/admin/policy/requests", {"pack": "default"}),
                          ("/v1/admin/sanctions/x/activate", {"rationale": "foreign administrator"})):
            r = self.c.post(url, json_body=body, token=foreign)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "E_PLATFORM"), url)
        self.assertEqual(self.svc.store.flag("kill_switch"), "0")


class SegregationAndWorkflowRules(ApiBase):
    def test_requester_cannot_take_risk_decisions(self):
        cid = drive(self.svc, self.wf, "clean_t2", finish=False)["case_id"]
        requester = self.wf.case(cid)["requester_id"]
        with self.assertRaises(PolicyError) as c:
            self.wf.decide_gate(Actor(requester, "senior_analyst"), cid, "G3", GateDecision(decision="APPROVE", rationale="approving my own request"))
        self.assertEqual(c.exception.code, "E_SOD")

    def test_resume_cannot_skip_screening(self):
        cid, _ = self.new_case()
        self.svc.store.update("cases", "case_id", cid, {"state": "INTAKE_REVIEW"})
        analyst = Actor("u_an", "analyst")
        self.wf.hold(analyst, cid, "waiting for the sponsor")
        with self.assertRaises(PolicyError):
            self.wf.resume(analyst, cid, "DUE_DILIGENCE")
        self.assertNotIn(self.wf.resume(analyst, cid)["state"], ("ON_HOLD", "ASSESSMENT"))


@unittest.skipUnless(IN_REPO, "repository root not present")
class LegacyApiIsDisabled(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("legacy_guard", REPO / "legacy/src/api/legacy_guard.py")
        self.guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.guard)

    def test_refuses_by_default_and_always_in_production(self):
        for envs, environ in ((("development",), {}), (("production",), {"LEGACY_DEMO_ENABLED": "1"}),
                              (("development",), {"APP_ENV": "staging", "LEGACY_DEMO_ENABLED": "1"})):
            with self.assertRaises(RuntimeError):
                self.guard.ensure_demo_only(*envs, environ=environ)
        self.guard.ensure_demo_only("development", environ={"LEGACY_DEMO_ENABLED": "1"})

    def test_the_application_calls_the_guard_before_creating_the_app(self):
        src = (REPO / "legacy/src/api/main.py").read_text()
        self.assertLess(src.index("ensure_demo_only(settings.app_env)"), src.index("app = FastAPI("))


if __name__ == "__main__":
    unittest.main()
