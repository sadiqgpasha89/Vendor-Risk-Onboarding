"""Sanctions list ingestion, persistence, fail-closed screening and re-screening. All list files here are small fictional fixtures."""
import base64
import hashlib
import hmac
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import yaml

from evals.harness import drive
from tests.asgi_client import Client
from tests.helpers import FROZEN, Base
from vro.agents.services import Services
from vro.api import build_app, create_app
from vro.config import Settings
from vro.models import GateDecision
from vro.policy import PolicyError
from vro.relist import apply_list_change
from vro.sanctions import ListRejected, ScreeningBlocked
from vro.sanctions_sources import ListFormatError, parse_eu_fsf, parse_ofac_sdn, parse_un_consolidated
from vro.util import iso, set_now
from vro.workflow import Actor

NOW = iso(FROZEN)
AML = Actor("u_aml", "aml")

OFAC = b"""<?xml version="1.0"?><sdnList xmlns="https://example.invalid/sdn">
 <publshInformation><Publish_Date>10/20/2026</Publish_Date><Record_Count>2</Record_Count></publshInformation>
 <sdnEntry><uid>1</uid><firstName>Test</firstName><lastName>PERSONOV</lastName><sdnType>Individual</sdnType><programList><program>TEST-EO</program></programList>
   <akaList><aka><firstName>Tess</firstName><lastName>PERSONOFF</lastName></aka></akaList></sdnEntry>
 <sdnEntry><uid>2</uid><lastName>EXAMPLE HOLDINGS</lastName><sdnType>Entity</sdnType></sdnEntry></sdnList>"""
UN = b"""<CONSOLIDATED_LIST dateGenerated="2026-10-20T00:00:00Z"><INDIVIDUALS><INDIVIDUAL><DATAID>10</DATAID><FIRST_NAME>Test</FIRST_NAME><SECOND_NAME>Personov</SECOND_NAME>
 <INDIVIDUAL_ALIAS><ALIAS_NAME>T. Personov</ALIAS_NAME></INDIVIDUAL_ALIAS></INDIVIDUAL></INDIVIDUALS>
 <ENTITIES><ENTITY><DATAID>11</DATAID><FIRST_NAME>Example Holdings</FIRST_NAME></ENTITY></ENTITIES></CONSOLIDATED_LIST>"""
EU = b"""<export xmlns="http://example.invalid/fsf" generationDate="2026-10-20T00:00:00+02:00"><sanctionEntity logicalId="5"><regulation programme="TST"/>
 <subjectType code="person"/><nameAlias wholeName="Test Personov"/><nameAlias firstName="Tess" lastName="Personoff"/></sanctionEntity></export>"""


def listing(entities, published=NOW, name="TEST_LIST"):
    return json.dumps({"list_name": name, "published_at": published, "entities": entities}).encode()


def ent(i, name, aliases=()):
    return {"entity_id": f"T-{i}", "name": name, "aliases": list(aliases), "type": "entity", "country": None}


FILLER = [ent(100 + i, f"Unrelated Placeholder Number {i}") for i in range(30)]


class Adapters(unittest.TestCase):
    def test_official_formats_names_aliases_and_dates(self):
        o = parse_ofac_sdn(OFAC)
        self.assertEqual([(e["entity_id"], e["name"], e["aliases"], e["type"]) for e in o.entities],
                         [("OFAC-1", "Test PERSONOV", ["Tess PERSONOFF"], "person"), ("OFAC-2", "EXAMPLE HOLDINGS", [], "entity")])
        self.assertEqual((o.declared_count, o.published_at[:10]), (2, "2026-10-20"))
        u = parse_un_consolidated(UN)
        self.assertEqual([(e["name"], e["aliases"]) for e in u.entities], [("Test Personov", ["T. Personov"]), ("Example Holdings", [])])
        e = parse_eu_fsf(EU)
        self.assertEqual((e.entities[0]["name"], e.entities[0]["aliases"], e.entities[0]["program"]), ("Test Personov", ["Tess Personoff"], "TST"))

    def test_malformed_wrong_format_and_dtd_are_refused(self):
        bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><sdnList>&a;</sdnList>'
        for parse, data in ((parse_ofac_sdn, b"<sdnList><sdnEntry>"), (parse_ofac_sdn, UN), (parse_un_consolidated, OFAC),
                            (parse_eu_fsf, b"not xml"), (parse_ofac_sdn, bomb), (parse_ofac_sdn, bomb.decode().encode("utf-16"))):
            with self.assertRaises(ListFormatError):
                parse(data)


def approved_settings(tmp: str, **source) -> Settings:
    """An 'approved' profile with one fixture source, as a deployment would configure it."""
    cfg = {"sources": {"feed": {"list_name": "TEST_LIST", "adapter": "json", "kind": "sanctions", "approved": True, "licence_basis": "fixture",
                                "max_age_days": 3, "min_entries": 2, "max_delisted_pct": 10, **source},
                       "synthetic_demo": {"list_name": "SYNTHETIC_SDN", "adapter": "json", "synthetic": True}}}
    path = Path(tmp) / "sources.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return Settings(db_path=str(Path(tmp) / "vro.db"), llm_provider="rules", app_env="test", sanctions_profile="approved", sanctions_config=str(path))


class ApprovedBase(unittest.TestCase):
    def setUp(self):
        set_now(FROZEN)
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = approved_settings(self.tmp.name)
        self.svc = Services(self.settings)
        self.reg = self.svc.sanctions

    def tearDown(self):
        set_now(None)
        self.tmp.cleanup()

    def load(self, entities, version="v1", svc=None, **kw):
        return (svc or self.svc).sanctions.import_list("feed", listing(entities, **kw), dataset_version=version, signed_by="feed", by="test")

    def blocked(self, svc=None) -> str:
        with self.assertRaises(ScreeningBlocked) as c:
            (svc or self.svc).sanctions.lists()
        return "; ".join(c.exception.reasons)


class FailClosed(ApprovedBase):
    def test_missing_list_blocks_and_demo_list_is_never_bootstrapped(self):
        self.assertIn("missing", self.blocked())
        self.assertEqual(self.svc.store.query("SELECT * FROM sanctions_versions"), [])

    def test_provenance_is_recorded(self):
        v = self.load(FILLER)["version_id"]
        row = self.reg.version(v)
        for k in ("source_id", "licence_basis", "dataset_version", "published_at", "retrieved_at", "checksum", "signed_by", "parser_result"):
            self.assertTrue(row[k], k)
        self.assertEqual(row["checksum"], hashlib.sha256(listing(FILLER)).hexdigest())
        self.assertEqual(len(self.reg.lists()), 1)

    def test_synthetic_content_or_source_is_refused(self):
        with self.assertRaisesRegex(ListRejected, "synthetic"):
            self.load(FILLER, name="SYNTHETIC_SDN")
        with self.assertRaisesRegex(ListRejected, "synthetic"):
            self.reg.import_list("synthetic_demo", listing(FILLER), dataset_version="x", by="t")
        self.assertIn("missing", self.blocked())

    def test_synthetic_list_already_in_database_blocks_screening(self):
        v = self.load(FILLER)["version_id"]
        self.svc.store.update("sanctions_versions", "version_id", v, {"synthetic": 1})
        self.assertIn("synthetic", self.blocked())

    def test_empty_short_malformed_and_bad_checksum_imports_are_persisted_failures(self):
        cases = [(listing([]), "empty"), (listing([ent(1, "Only One")]), "minimum"), (b"{broken", "JSON"),
                 (listing([ent(1, "A Co"), ent(1, "B Co")]), "duplicate"), (listing([ent(1, "A Co"), {"entity_id": "x"}]), "unusable"),
                 (listing(FILLER, published="2027-01-01T00:00:00+00:00"), "future"), (listing(FILLER, published=None), "publication date")]
        for data, why in cases:
            with self.assertRaisesRegex(ListRejected, why):
                self.reg.import_list("feed", data, dataset_version="bad", by="t")
        with self.assertRaisesRegex(ListRejected, "checksum"):
            self.reg.import_list("feed", listing(FILLER), dataset_version="bad", checksum="0" * 64, by="t")
        self.assertEqual({r["status"] for r in self.reg.versions("feed")}, {"REJECTED", "FAILED"})
        self.assertIsNone(self.reg.active("feed"))

    def test_failed_refresh_blocks_until_an_administrator_resolves_it(self):
        good = self.load(FILLER)["version_id"]
        with self.assertRaises(ListRejected) as c:
            self.reg.import_list("feed", b"{broken", dataset_version="v2", by="t")
        self.assertIn("failed refresh", self.blocked())
        with self.assertRaisesRegex(ListRejected, "rationale"):
            self.reg.resolve_failure(c.exception.version_id, by="admin", rationale="ok")
        self.reg.resolve_failure(c.exception.version_id, by="admin", rationale="publisher outage confirmed, keep current")
        self.assertEqual(self.reg.active("feed")["version_id"], good)
        self.assertTrue(self.reg.lists())

    def test_successful_refresh_clears_failure_and_staleness(self):
        self.load(FILLER)
        with self.assertRaises(ListRejected):
            self.reg.import_list("feed", b"{broken", dataset_version="v2", by="t")
        set_now(FROZEN + timedelta(days=4))
        self.assertIn("stale", self.blocked())
        self.assertFalse(self.load(FILLER, "v1-again")["changed"])
        self.assertTrue(self.reg.lists())

    def test_old_publication_expires_even_if_refetched(self):
        s = approved_settings(self.tmp.name, max_publication_age_days=30)
        svc = Services(s)
        self.load(FILLER, svc=svc, published="2026-08-01T00:00:00+00:00")
        self.assertIn("expired", self.blocked(svc))

    def test_tampered_entities_are_invalid(self):
        v = self.load(FILLER)["version_id"]
        self.svc.store.update("sanctions_versions", "version_id", v, {"entities": FILLER[:5]})
        self.assertIn("invalid", self.blocked(Services(self.settings)))

    def test_large_delisting_is_held_then_activated_or_rolled_back(self):
        first = self.load(FILLER)["version_id"]
        with self.assertRaisesRegex(ListRejected, "delisted") as c:
            self.load(FILLER[:10], "v2", published=iso(FROZEN + timedelta(minutes=1)))
        self.assertEqual(self.reg.version(c.exception.version_id)["status"], "HELD")
        self.assertIn("failed refresh", self.blocked())
        self.reg.activate(c.exception.version_id, by="admin", rationale="publisher confirmed mass delisting")
        self.assertEqual(self.reg.lists()[0].version_id, c.exception.version_id)
        before = self.reg.current_versions()
        set_now(FROZEN + timedelta(hours=1))
        self.reg.activate(first, by="admin", rationale="rolling back a faulty publication")
        self.assertEqual(len(self.reg.lists()[0].entities), len(FILLER))
        self.assertNotEqual(before, self.reg.current_versions())

    def test_older_publication_cannot_replace_newer(self):
        self.load(FILLER)
        with self.assertRaisesRegex(ListRejected, "older than the active"):
            self.load(FILLER + [ent(1, "Extra Co")], "v0", published="2026-01-01T00:00:00+00:00")

    def test_activation_is_shared_by_all_replicas_and_survives_restart(self):
        a, b = self.svc, Services(self.settings)
        self.load(FILLER, svc=a)
        first = b.sanctions.lists()[0].version_id
        self.load(FILLER + [ent(1, "Newly Listed Co")], "v2", svc=a, published=iso(FROZEN + timedelta(minutes=1)))
        for replica in (a, b, Services(self.settings)):
            sl = replica.sanctions.lists()[0]
            self.assertNotEqual(sl.version_id, first)
            self.assertIn("T-1", sl.entities)
        self.assertEqual(len(a.store.query("SELECT * FROM sanctions_versions WHERE status='ACTIVE'")), 1)


class Rescreening(Base):
    """Demo profile: list changes against live cases."""

    def publish(self, entities, version, minutes=1):
        data = listing(entities, published=iso(FROZEN + timedelta(minutes=minutes)), name="SYNTHETIC_SDN")
        self.svc.sanctions.import_list("synthetic_demo", data, dataset_version=version, by="test")
        return apply_list_change(self.svc, "test")

    def to_contracting(self):
        cid = drive(self.svc, self.wf, "clean_t2", finish=False)["case_id"]
        if self.wf.case(cid)["state"] == "HUMAN_REVIEW":
            self.wf.decide_gate(Actor("u_senior", "senior_analyst"), cid, "G3", GateDecision(decision="APPROVE", rationale="reviewed all findings"))
        self.assertEqual(self.wf.case(cid)["state"], "CONTRACTING")
        return cid

    def rows(self, cid, current=True):
        clause = "IS NULL" if current else "IS NOT NULL"
        return self.svc.store.query(f"SELECT * FROM screening_results WHERE case_id=? AND superseded_at {clause} AND auto_disposition='POTENTIAL_MATCH'", (cid,))

    def vendor_name(self, cid):
        return self.wf.case(cid)["intake"]["legal_name"]

    def test_new_listing_creates_review_task_with_provenance_and_blocks_approval(self):
        cid = self.to_contracting()
        out = self.publish([ent(1, self.vendor_name(cid))], "v2")
        self.assertIn(cid, out["cases_needing_review"])
        task = self.svc.store.one("SELECT * FROM gate_tasks WHERE case_id=? AND gate='G1' AND status='OPEN'", (cid,))
        self.assertTrue(task["payload"]["list_versions"]["synthetic_demo"])
        with self.assertRaises(PolicyError) as c:
            self.wf.complete_contracting(Actor("u_senior", "senior_analyst"), cid)
        self.assertEqual(c.exception.code, "E_SANCTIONS_UNRESOLVED")

    def test_unchanged_entry_carries_decision_but_changed_entry_needs_new_review(self):
        cid = self.to_contracting()
        name = self.vendor_name(cid)
        self.publish([ent(1, name)], "v2")
        row = self.rows(cid)[0]
        self.wf.decide_screening(AML, cid, row["screening_id"], "CLEAR", "different registration and address")
        self.assertIsNone(self.svc.store.one("SELECT 1 x FROM gate_tasks WHERE case_id=? AND gate='G1' AND status='OPEN'", (cid,)))
        out = self.publish([ent(1, name), ent(2, "Another Unrelated Body")], "v3", 2)
        self.assertNotIn(cid, out["cases_needing_review"])
        self.assertEqual(self.rows(cid)[0]["human_disposition"], "CLEAR")
        out = self.publish([ent(1, name, ["Brand New Alias"])], "v4", 3)
        self.assertIn(cid, out["cases_needing_review"])
        self.assertIsNone(self.rows(cid)[0]["human_disposition"])
        history = self.rows(cid, current=False)
        self.assertTrue(any("no longer applies" in r["stale_reason"] for r in history))
        with self.assertRaises(PolicyError):
            self.wf.decide_screening(AML, cid, history[0]["screening_id"], "CLEAR", "should not be accepted")

    def test_delisting_marks_the_old_decision_stale(self):
        cid = self.to_contracting()
        self.publish([ent(1, self.vendor_name(cid))], "v2")
        self.wf.decide_screening(AML, cid, self.rows(cid)[0]["screening_id"], "CLEAR", "different registration and address")
        self.publish([ent(9, "Somebody Else Entirely")], "v3", 2)
        self.assertEqual(self.rows(cid), [])
        self.assertTrue(self.rows(cid, current=False))
        self.assertTrue(self.svc.store.one("SELECT 1 x FROM questions WHERE case_id=? AND to_role='aml' AND text LIKE '%invalidated%'", (cid,)))

    def test_confirmed_match_on_onboarded_vendor_suspends_it(self):
        cid = drive(self.svc, self.wf, "clean_t2")["case_id"]
        self.publish([ent(1, self.vendor_name(cid))], "v2")
        self.wf.decide_screening(AML, cid, self.rows(cid)[0]["screening_id"], "CONFIRM_MATCH", "same entity, same registration")
        v = self.svc.store.get("vendor", "vendor_id", self.wf.case(cid)["vendor_id"])
        self.assertIn(v["status"], ("SUSPENDED", "REJECTED"))

    def test_blocked_list_holds_new_cases_and_approvals_until_restored(self):
        cid = self.to_contracting()
        with self.assertRaises(ListRejected):
            self.svc.sanctions.import_list("synthetic_demo", b"{broken", dataset_version="v2", by="t")
        with self.assertRaises(PolicyError) as c:
            self.wf.complete_contracting(Actor("u_senior", "senior_analyst"), cid)
        self.assertEqual(c.exception.code, "E_SCREENING_BLOCKED")
        new = drive(self.svc, self.wf, "tier3_light", finish=False)
        self.assertEqual(new["state"], "SCREENING")
        self.assertTrue(self.wf.case(new["case_id"])["context"]["screening_blocked"])
        bad = self.svc.sanctions.versions("synthetic_demo")[0]
        self.svc.sanctions.resolve_failure(bad["version_id"], by="admin", rationale="bad file from the feed, keep current list")
        apply_list_change(self.svc, "admin")
        self.assertNotEqual(self.wf.case(new["case_id"])["state"], "SCREENING")
        self.assertNotIn("screening_blocked", self.wf.case(new["case_id"])["context"])
        self.wf.complete_contracting(Actor("u_senior", "senior_analyst"), cid)


PROD_ENV = {"APP_ENV": "prod", "VRO_DEV_AUTH": "0", "OIDC_ISSUER": "https://idp.invalid/", "OIDC_AUDIENCE": "vro", "LLM_PROVIDER": "ollama",
            "WEBHOOK_SECRET_SANCTIONS": "s" * 32, "WEBHOOK_SECRET_PORTAL": "p" * 32, "VRO_DATABASE_URL": "", "VRO_PLATFORM_TENANT": "t_ops", "VRO_MALWARE_SCANNER": "none"}


class ProductionStartup(unittest.TestCase):
    def setUp(self):
        set_now(FROZEN)
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = approved_settings(self.tmp.name)
        self.env = {**PROD_ENV, "VRO_DB_PATH": self.settings.db_path, "VRO_SANCTIONS_CONFIG": self.settings.sanctions_config}

    def tearDown(self):
        set_now(None)
        self.tmp.cleanup()

    def start(self, **env):
        # these tests are about list readiness, on SQLite; the database requirements are covered by tests/test_pg_rls.py
        with mock.patch.dict(os.environ, {**self.env, **env}), mock.patch("vro.security.database_problems", return_value=[]), \
                mock.patch("vro.api._verified_services", side_effect=Services):
            return create_app()

    def load(self, published=NOW):
        Services(self.settings).sanctions.import_list("feed", listing(FILLER, published=published), dataset_version="v1", by="t")

    def test_refuses_without_a_list_then_starts_with_one(self):
        with self.assertRaisesRegex(RuntimeError, "missing"):
            self.start()
        self.load()
        self.assertTrue(self.start())

    def test_refuses_demo_profile_stale_synthetic_empty_and_unapproved(self):
        self.load()
        with self.assertRaisesRegex(RuntimeError, "demo"):
            self.start(VRO_SANCTIONS_PROFILE="demo")
        set_now(FROZEN + timedelta(days=10))
        with self.assertRaisesRegex(RuntimeError, "stale"):
            self.start()
        set_now(FROZEN)
        svc = Services(self.settings)
        vid = svc.sanctions.active("feed")["version_id"]
        for change, why in (({"synthetic": 1}, "synthetic"), ({"synthetic": 0, "entity_count": 0}, "empty")):
            svc.store.update("sanctions_versions", "version_id", vid, change)
            with self.assertRaisesRegex(RuntimeError, why):
                self.start()
        with self.assertRaisesRegex(RuntimeError, "no sanctions source is approved"):
            self.start(VRO_SANCTIONS_CONFIG="")


class Webhook(Base):
    def post(self, svc, body: bytes, secret: str, nonce: str):
        ts = str(FROZEN.timestamp())
        sig = hmac.new(secret.encode(), f"{ts}.{nonce}.".encode() + body, hashlib.sha256).hexdigest()
        return Client(build_app(svc)).post("/v1/webhooks/sanctions-list-updated", data=body,
                                           headers={"x-timestamp": ts, "x-nonce": nonce, "x-signature": sig})

    def body(self, content, **extra):
        return json.dumps({"source_id": "synthetic_demo", "dataset_version": "v2", "checksum": hashlib.sha256(content).hexdigest(),
                           "content_base64": base64.b64encode(content).decode(), **extra}).encode()

    def test_typed_payload_and_rejection_are_reported(self):
        secret = self.svc.settings.webhook_secrets["sanctions-list-updated"]
        self.assertEqual(self.post(self.svc, b'{"entities": []}', secret, "a").status_code, 422)
        self.assertEqual(self.post(self.svc, self.body(b"x", surprise=1), secret, "b").status_code, 422)
        r = self.post(self.svc, self.body(b"{broken"), secret, "c")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "E_LIST_REJECTED"))
        self.assertFalse(self.svc.sanctions.health()["ok"])

    def test_per_source_secret_identifies_the_feed(self):
        self.svc.settings.sanctions_source_secrets = {"synthetic_demo": "own-secret"}
        body = self.body(listing([ent(1, "Some Co")], name="SYNTHETIC_SDN"))
        self.assertEqual(self.post(self.svc, body, self.svc.settings.webhook_secrets["sanctions-list-updated"], "d").status_code, 401)
        self.assertEqual(self.post(self.svc, body, "own-secret", "e").status_code, 200)

    def test_production_requires_a_per_source_secret(self):
        self.svc.settings.app_env = "prod"
        body = self.body(listing([ent(1, "Some Co")]))
        r = self.post(self.svc, body, self.svc.settings.webhook_secrets["sanctions-list-updated"], "f")
        self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main()
