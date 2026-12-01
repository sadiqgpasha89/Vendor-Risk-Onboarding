"""Policy governance and boundaries. The "reviewed" provenance and benchmark built here are TEST FIXTURES, not regulatory validation."""
import copy
import re
import shutil
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import yaml

from evals.benchmark import run as run_benchmark
from evals.harness import drive, load
from tests.asgi_client import Client
from tests.helpers import FROZEN, Base
from vro.agents.services import Services
from vro.api import build_app
from vro.config import Settings
from vro.governance import RULE_IDS, inventory, load_snapshot, provenance_problems, version_of
from vro.models import GateDecision, VendorIntake
from vro.policy import PolicyError
from vro.util import set_now
from vro.workflow import Actor, Workflow

APP = Path(__file__).resolve().parent.parent
TODAY = FROZEN.date()


def reviewed_record(item: str) -> dict:
    return {"class": "regulatory" if item.startswith("region.") else "business", "owner": "Test Owner", "applicability": "test fixture",
            "effective_date": "2026-01-01", "review_due": "2027-01-01", "reviewed_by": "Test Reviewer", "status": "reviewed",
            "source": {"instrument": "TEST FIXTURE", "section": "0"}}


class Inventory(unittest.TestCase):
    def test_rule_list_matches_the_rules(self):
        src = (APP / "vro/analysis/rules.py").read_text()
        used = set(re.findall(r'"((?:SEC|FIN|RES|PRV|REG|DOC|ENT|CNC)-\d{3}|CON-(?:001|breach-hours|liability))"', src))
        self.assertEqual(used - set(RULE_IDS), set())

    def test_shipped_pack_has_a_stub_for_every_item_and_none_is_claimed_reviewed(self):
        snap = load_snapshot(str(APP / "policy"), "default")
        records = snap["provenance"]["items"]
        self.assertEqual(set(inventory(snap)), set(records), "run python -m tools.provenance_scaffold")
        self.assertEqual({r["status"] for r in records.values()}, {"unreviewed"})
        self.assertGreaterEqual(len(provenance_problems(snap, TODAY)), len(records))

    def test_each_missing_or_expired_field_is_a_problem(self):
        snap = load_snapshot(str(APP / "policy"), "default")
        snap["provenance"] = {"owner": "Test Owner", "items": {i: reviewed_record(i) for i in inventory(snap)}}
        self.assertEqual(provenance_problems(snap, TODAY), [])
        item = "region.EU.clause.audit_rights"
        for change, needle in (({"owner": ""}, "owner"), ({"status": "draft"}, "not reviewed"), ({"effective_date": "2027-06-01"}, "not effective"),
                               ({"review_due": "2026-01-02"}, "overdue"), ({"source": {"instrument": "x"}}, "source.section"), ({"class": ""}, "class")):
            s = copy.deepcopy(snap)
            s["provenance"]["items"][item].update(change)
            problems = provenance_problems(s, TODAY)
            self.assertEqual(len(problems), 1, problems)
            self.assertIn(needle, problems[0])


class Boundaries(Base):
    def intake(self, **kw):
        base = load("clean_t2")[0]
        base.update(industry="software", subcontractors_confirmed_none=True, subcontractors=[], annual_spend_usd=250000,
                    declared_owners=[{"name": "A Holder", "pct": 60}], country_iso2="DE")
        base["data_access"] = {"data_types": ["internal"], "volume": "low", "access_type": "read_only", "storage_locations": ["DE"]}
        base.update(kw)
        return VendorIntake.model_validate(base)

    def test_tier_thresholds_are_inclusive(self):
        score = self.svc.scoring.inherent(self.intake()).inherent_score
        for name, tier in (("t1_min", 1), ("t2_min", 2), ("t3_min", 3)):
            cfg = copy.deepcopy(self.svc.scoring.cfg)
            cfg["floors"] = {k: 4 for k in cfg["floors"]}
            cfg["tiers"] = {"t1_min": 101, "t2_min": 101, "t3_min": 101, **{name: score}}
            self.svc.scoring.cfg = cfg
            self.assertEqual(self.svc.scoring.inherent(self.intake()).tier, tier, name)
            cfg["tiers"][name] = score + 0.01
            self.assertEqual(self.svc.scoring.inherent(self.intake()).tier, 4, name)

    def test_residual_band_edges(self):
        b = self.svc.scoring.cfg["residual_bands"]
        for value, band in ((b["low_max"] - 0.01, "LOW"), (b["low_max"], "MEDIUM"), (b["medium_max"], "HIGH"), (b["high_max"], "CRITICAL")):
            self.assertEqual(self.svc.scoring.band(value), band)

    def test_regulatory_floors(self):
        self.assertLessEqual(self.svc.scoring.inherent(self.intake(regulatory_critical=True)).tier, 2)
        card = self.intake(data_access={"data_types": ["payment_card"], "volume": "low", "access_type": "read_only"})
        self.assertLessEqual(self.svc.scoring.inherent(card).tier, 2)

    def test_known_inputs_need_no_assumptions(self):
        self.assertEqual(self.svc.scoring.inherent(self.intake()).assumptions, [])

    def test_each_unknown_is_explicit(self):
        for change, needle in (({"country_iso2": "ZZ"}, "country ZZ"), ({"industry": None}, "industry not stated"), ({"industry": "alchemy"}, "not recognised"),
                               ({"subcontractors_confirmed_none": False}, "subcontractors"), ({"declared_owners": []}, "beneficial owner"),
                               ({"annual_spend_usd": None}, "spend unknown"),
                               ({"data_access": {"data_types": ["unknown"], "volume": "low", "access_type": "read_only"}}, "classification is unknown")):
            tp = self.svc.scoring.inherent(self.intake(**change))
            self.assertTrue(any(needle in a for a in tp.assumptions), (change, tp.assumptions))
        unknown_data = self.intake(data_access={"data_types": ["unknown"], "volume": "none", "access_type": "none"}, criticality_hint="low")
        tp = self.svc.scoring.inherent(unknown_data)
        self.assertLessEqual(tp.tier, 2)
        self.assertIn("unknown_data_type", tp.floors_applied)
        self.assertLessEqual(self.svc.scoring.inherent(self.intake(country_iso2="ZZ", criticality_hint="low")).tier, 3)

    def test_multiple_jurisdictions_combine_and_unsupported_ones_are_declared(self):
        eu, both = self.svc.policy.plan(2, ["EU"]), self.svc.policy.plan(2, ["EU", "IN"])
        self.assertLess(set(eu["required_clauses"]), set(both["required_clauses"]))
        self.assertIn("regulator_inspection_access", both["required_clauses"])
        cid = drive(self.svc, self.wf, "clean_t2", finish=False, intake_patch={"jurisdictions": ["EU", "UK"]})["case_id"]
        a = self.svc.store.one("SELECT * FROM assessments WHERE case_id=?", (cid,))
        self.assertIn("no policy pack for jurisdiction UK: only the base policy was applied", a["assumptions"])
        self.assertEqual(a["policy_version"], self.svc.policy.version)
        packet = Client(build_app(self.svc)).get(f"/v1/cases/{cid}/packet", token="dev.u.analyst").text
        for needle in (self.svc.policy.version, self.svc.scoring.version, "no policy pack for jurisdiction UK"):
            self.assertIn(needle, packet)


class Enforced(unittest.TestCase):
    A1, A2 = "dev.ad1.admin", "dev.ad2.admin"
    SIGNERS = (("compliance", "dev.co.compliance"), ("legal", "dev.lg.legal"), ("risk_owner", "dev.ro.committee"))

    def setUp(self):
        set_now(FROZEN)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        shutil.copytree(APP / "policy", root / "policy")
        self.pack = root / "policy/packs/default"
        shutil.copytree(APP / "data/synth", root / "data/synth")
        (root / "evals").mkdir()
        bench = yaml.safe_load((APP / "evals/benchmark_synthetic.yaml").read_text())
        bench.update(kind="reviewed", independent=True, reviewed_by="TEST FIXTURE REVIEWER")
        (root / "evals/reviewed.yaml").write_text(yaml.safe_dump(bench))
        self.settings = Settings(db_path=str(root / "vro.db"), llm_provider="rules", app_env="test", policy_governance="enforced",
                                 policy_dir=str(root / "policy"), policy_benchmark=str(root / "evals/reviewed.yaml"), job_embedded_workers=0)
        self.svc = Services(self.settings)
        self.wf = Workflow(self.svc)
        self.c = Client(build_app(self.svc))

    def tearDown(self):
        set_now(None)
        self.tmp.cleanup()

    def review_provenance(self):
        snap = load_snapshot(self.settings.policy_dir, "default")
        (self.pack / "provenance.yaml").write_text(yaml.safe_dump({"owner": "Test Owner", "items": {i: reviewed_record(i) for i in inventory(snap)}}))

    def post(self, url, token, body=None):
        return self.c.post(url, json_body=body or {}, token=token)

    def request(self, **body):
        r = self.post("/v1/admin/policy/requests", self.A1, body or {"pack": "default"})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["activation_id"], r.json()["version"]

    def sign_all(self, aid):
        for capacity, token in self.SIGNERS:
            r = self.post(f"/v1/admin/policy/requests/{aid}/signoffs", token, {"capacity": capacity, "rationale": "reviewed the pack and its benchmark"})
            self.assertEqual(r.status_code, 201, r.text)

    def activate(self, **body):
        aid, version = self.request(**body)
        if "version" not in body:
            self.assertTrue(self.post(f"/v1/admin/policy/requests/{aid}/eval", self.A1).json()["passed"])
            self.sign_all(aid)
        r = self.post(f"/v1/admin/policy/requests/{aid}/approve", self.A2)
        self.assertEqual(r.status_code, 200, r.text)
        return version, r.json()

    def code(self, response):
        return response.json()["error"]["code"]

    def test_unapproved_policy_decides_nothing(self):
        case = self.wf.create_case(Actor("s", "sponsor"), load("clean_t2")[0])
        self.assertEqual(case["state"], "TIERING")
        self.assertIsNone(case["proposed_tier"])
        self.assertTrue(case["context"]["policy_blocked"])
        self.assertEqual(self.svc.store.query("SELECT * FROM assessments"), [])
        with self.assertRaises(PolicyError) as c:
            self.wf.decide_gate(Actor("sr", "senior_analyst"), case["case_id"], "G2", GateDecision(decision="CONFIRM", rationale="confirm anyway"))
        self.assertEqual(c.exception.code, "E_POLICY_UNAPPROVED")
        self.review_provenance()
        self.activate()
        self.assertIsNotNone(self.wf.advance(case["case_id"])["proposed_tier"])
        self.assertNotIn("policy_blocked", self.wf.case(case["case_id"])["context"])

    def test_activation_requires_evaluation_provenance_signoffs_and_four_eyes(self):
        aid, _ = self.request()
        url = f"/v1/admin/policy/requests/{aid}"
        self.assertEqual(self.code(self.post(url + "/approve", self.A2)), "E_EVAL_GATE")
        self.assertTrue(self.post(url + "/eval", self.A1).json()["passed"])
        self.assertEqual(self.code(self.post(url + "/approve", self.A2)), "E_PROVENANCE")
        self.review_provenance()
        self.assertEqual(self.code(self.post(url + "/approve", self.A2)), "E_POLICY_DRIFT", "the old request still refers to the unreviewed files")
        aid, _ = self.request()
        url = f"/v1/admin/policy/requests/{aid}"
        self.post(url + "/eval", self.A1)
        self.assertEqual(self.code(self.post(url + "/approve", self.A2)), "E_SIGNOFF")
        body = {"capacity": "legal", "rationale": "reviewed the pack and its benchmark"}
        self.assertEqual(self.post(url + "/signoffs", "dev.co.compliance", body).status_code, 403, "compliance cannot sign as legal")
        self.assertEqual(self.post(url + "/signoffs", "dev.lg.legal", {**body, "rationale": "ok"}).status_code, 409)
        self.assertEqual(self.post(url + "/signoffs", "dev.lg.legal.t_other", body).status_code, 403, "platform tenant only")
        self.sign_all(aid)
        self.assertEqual(self.code(self.post(url + "/approve", self.A1)), "E_4EYES")
        self.assertEqual(self.post(url + "/approve", self.A2).status_code, 200)
        self.assertEqual(self.svc.policy_problems(), [])

    def test_synthetic_benchmark_cannot_support_signoff(self):
        report = run_benchmark(APP / "evals/benchmark_synthetic.yaml")
        self.assertTrue(report["passed"])
        self.assertFalse(report["supports_signoff"])
        self.settings.policy_benchmark = str(APP / "evals/benchmark_synthetic.yaml")
        self.review_provenance()
        aid, _ = self.request()
        r = self.post(f"/v1/admin/policy/requests/{aid}/eval", self.A1).json()
        self.assertFalse(r["passed"])

    def test_files_changed_after_request_are_refused(self):
        self.review_provenance()
        aid, _ = self.request()
        self.post(f"/v1/admin/policy/requests/{aid}/eval", self.A1)
        self.sign_all(aid)
        p = self.pack / "scoring.yaml"
        p.write_text(p.read_text().replace("t1_min: 70", "t1_min: 95"))
        self.assertEqual(self.code(self.post(f"/v1/admin/policy/requests/{aid}/approve", self.A2)), "E_POLICY_DRIFT")

    def new_version(self):
        p = self.pack / "gates.yaml"
        p.write_text(p.read_text().replace("conditional_max_days: 30", "conditional_max_days: 20"))

    def test_effective_dates_rollback_and_immutability(self):
        self.review_provenance()
        first, _ = self.activate()
        self.new_version()
        second, out = self.activate(pack="default", effective_from=(FROZEN + timedelta(days=7)).date().isoformat())
        self.assertEqual((out["status"], out["policy_version"]), ("SCHEDULED", first))
        self.assertEqual(self.svc.policy.gates["conditional_max_days"], 30)
        set_now(FROZEN + timedelta(days=8))
        replica = Services(self.settings)
        replica.refresh_policy()
        self.assertEqual((replica.policy.version, replica.policy.gates["conditional_max_days"]), (second, 20))
        _, out = self.activate(version=first)                                       # rollback, still four-eyes
        self.assertEqual(out["policy_version"], first)
        self.assertEqual(self.post("/v1/admin/policy/requests", self.A1, {"version": "default@never"}).status_code, 404)
        for sql in ("UPDATE policy_versions SET snapshot='{}'", "DELETE FROM policy_signoffs", "UPDATE policy_activation_log SET version='x'"):
            with self.assertRaises(Exception, msg=sql):
                self.svc.store.execute(sql)
        self.assertEqual(version_of(self.svc.governance.snapshot(first)), first)

    def test_expired_review_stops_decisions(self):
        self.review_provenance()
        self.activate()
        set_now(FROZEN + timedelta(days=200))
        self.assertTrue(any("overdue" in p for p in self.svc.policy_problems()))

    def test_policy_change_mid_case_forces_reassessment(self):
        self.review_provenance()
        first, _ = self.activate()
        cid = drive(self.svc, self.wf, "clean_t2", finish=False)["case_id"]
        self.assertEqual(self.wf.case(cid)["state"], "HUMAN_REVIEW")
        old = self.svc.store.one("SELECT * FROM assessments WHERE case_id=?", (cid,))
        self.new_version()
        set_now(FROZEN + timedelta(hours=1))
        second, _ = self.activate()
        approve = GateDecision(decision="APPROVE", rationale="findings reviewed")
        with self.assertRaises(PolicyError) as c:
            self.wf.decide_gate(Actor("an", "analyst"), cid, "G3", approve)
        self.assertEqual(c.exception.code, "E_POLICY_CHANGED")
        self.assertEqual(self.wf.case(cid)["state"], "TIERING")
        self.wf.decide_gate(Actor("sr", "senior_analyst"), cid, "G2", GateDecision(decision="CONFIRM", rationale="agree under the new policy"))
        self.assertEqual(self.wf.case(cid)["state"], "HUMAN_REVIEW")
        self.wf.decide_gate(Actor("an", "analyst"), cid, "G3", approve)
        rows = self.svc.store.query("SELECT * FROM assessments WHERE case_id=? ORDER BY created_at, rowid", (cid,))
        self.assertEqual((rows[0], rows[-1]["policy_version"]), (old, second), "the earlier decision snapshot is untouched")
        self.assertEqual(self.svc.store.one("SELECT policy_version FROM approvals WHERE case_id=? AND gate='G3'", (cid,))["policy_version"], second)
        self.assertNotEqual(first, second)


class ProductionIsEnforced(unittest.TestCase):
    def test_cannot_be_turned_off(self):
        self.assertEqual(Settings(app_env="prod", policy_governance="demo").policy_governance, "enforced")
        self.assertEqual(Settings(app_env="test").policy_governance, "demo")


if __name__ == "__main__":
    unittest.main()
