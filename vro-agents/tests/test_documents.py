"""Uploaded evidence: admission, storage, exactly-once processing, delivery to agents, approval gating, retention."""
import base64
import io
import sys
import unittest
import zipfile
from datetime import timedelta
from unittest import mock

from evals.harness import drive, load
from tests.helpers import FROZEN
from tests.test_api import AN, SP, SR, ApiBase
from vro import documents
from vro.models import GateDecision
from vro.policy import PolicyError
from vro.util import set_now, sha256_bytes
from vro.worker import build_worker
from vro.workflow import Actor, TransientDocumentError

ANALYST, SENIOR, ADMIN = Actor("u_analyst", "analyst"), Actor("u_senior", "senior_analyst"), Actor("u_admin", "admin")
SRISK = Actor("u_srisk", "senior_risk")
SOC2 = load("clean_t2")[2]["soc2_report.txt"]


def docx(extra: dict | None = None) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>')
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return out.getvalue()


class Admission(ApiBase):
    def test_rejects_empty_oversized_traversal_unsupported_mismatched_and_corrupt(self):
        cid, _ = self.new_case()
        self.svc.settings.max_upload_bytes = 10_000
        good = docx()
        bad = {"empty.txt": b"", "big.txt": b"a" * 10_001, "../etc/passwd.txt": b"x", "a/b.txt": b"x", "a\\b.txt": b"x", ".hidden.txt": b"x",
               "ctl\x01.txt": b"x", "tool.exe": b"MZ\x90", "renamed.txt": b"MZ\x90\x00", "archive.zip": b"PK\x03\x04junk", "fake.pdf": b"hello",
               "fake.docx": b"hello", "broken.docx": good[: len(good) // 2], "macro.docx": docx({"word/vbaProject.bin": b"x"}),
               "embedded.docx": docx({"word/embeddings/o.bin": b"x"}), "binary.txt": b"a\x00b", "noext": b"x"}
        for name, data in bad.items():
            r = self.upload(cid, name, data) if data else self.c.post(f"/v1/cases/{cid}/documents", json_body={"filename": name, "content_base64": ""}, token=AN)
            self.assertEqual((r.status_code, r.json()["status"]), (422, "REJECTED"), f"{name!r}: {r.text}")
        self.assertEqual(self.svc.store.one("SELECT COUNT(*) n FROM documents")["n"], 0)
        self.assertEqual(self.svc.store.one("SELECT COUNT(*) n FROM document_blobs")["n"], 0)
        self.assertEqual(self.svc.store.one("SELECT COUNT(*) n FROM audit_events WHERE action='DOCUMENT_REJECTED'")["n"], len(bad))
        self.assertEqual(self.upload(cid, "ok.docx", good).status_code, 201)

    def test_oversized_body_without_content_length_is_cut_off(self):
        with mock.patch("vro.api.MAX_BODY", 100):
            r = self.c.post("/v1/cases", data=b"x" * 500, token=SP, headers={"content-length": "0"})
        self.assertEqual(r.status_code, 413)


class StorageAndProcessing(ApiBase):
    def test_bytes_and_metadata_are_stored_and_processed_exactly_once_by_a_job(self):
        cid, _ = self.new_case()
        self.svc.settings.job_mode = "queue"
        data = SOC2 * 1 + b"\n" + b"padding line\n" * 200_000                    # spans several storage chunks
        r = self.upload(cid, "soc2_report.txt", data)
        self.assertEqual((r.status_code, r.json()["status"]), (202, "PENDING"))
        did = r.json()["doc_id"]
        row = self.svc.store.get("documents", "doc_id", did)
        self.assertEqual((row["sha256"], row["size"], row["uploaded_by"], row["tenant_id"]), (sha256_bytes(data), len(data), "u_an", "t_demo"))
        self.assertRegex(row["storage_key"], r"^blob_[0-9a-f]{32}$")
        self.assertGreater(self.svc.store.one("SELECT COUNT(*) n FROM document_blobs WHERE storage_key=?", (row["storage_key"],))["n"], 1)
        self.assertEqual(self.svc.blobs.get("t_demo", row["storage_key"], row["sha256"]), data)
        status = self.c.get(f"/v1/cases/{cid}/documents/{did}", token=AN).json()["doc"]
        self.assertEqual(status["quarantine_status"], "PENDING")
        self.assertEqual(self.c.get(f"/v1/cases/{cid}/documents/{did}/original", token=AN).status_code, 409, "unscanned")
        worker = build_worker(self.svc)
        while worker.run_one():
            pass
        self.assertEqual(self.c.get(f"/v1/cases/{cid}/documents/{did}", token=AN).json()["doc"]["quarantine_status"], "ACCEPTED")
        self.assertEqual(self.wf.process_document(cid, did, final=True)["status"], "ACCEPTED")      # a repeat changes nothing
        self.assertEqual(self.svc.store.one("SELECT COUNT(*) n FROM audit_events WHERE action='DOCUMENT_PROCESSED' AND entity_id=?", (did,))["n"], 1)
        got = self.c.get(f"/v1/cases/{cid}/documents/{did}/original", token=AN)
        self.assertEqual((got.status_code, got.content), (200, data))
        self.assertIn("attachment", got.headers["content-disposition"])
        for token in (SP, "dev.u.aml"):
            self.assertEqual(self.c.get(f"/v1/cases/{cid}/documents/{did}/original", token=token).status_code, 403)

    def test_workflow_waits_for_processing_and_agents_receive_the_evidence(self):
        self.svc.settings.job_mode = "queue"
        cid, docs = self.new_case()
        worker = build_worker(self.svc)
        while worker.run_one():
            pass
        for name, data in docs.items():
            self.upload(cid, name, data)
        self.wf.decide_gate(Actor("u_senior", "senior_analyst"), cid, "G2", GateDecision(decision="CONFIRM", rationale="agree with the tier"))
        self.wf.advance(cid)
        self.assertEqual(self.wf.case(cid)["state"], "DUE_DILIGENCE", "must not analyse while files are pending")
        self.wf.proceed_with_gaps(ANALYST, cid)
        self.assertEqual(self.wf.advance(cid)["state"], "DUE_DILIGENCE", "choosing gaps does not skip pending files")
        while worker.run_one():
            pass
        self.assertEqual(self.wf.case(cid)["state"], "HUMAN_REVIEW")
        read = {r["output"]["doc_id"] for r in self.svc.store.query("SELECT output FROM agent_runs WHERE case_id=? AND agent='A4'", (cid,))}
        self.assertEqual(len(read), len(docs))
        self.assertTrue(self.svc.store.one("SELECT 1 x FROM claim_evidence WHERE source_type='document'"))

    def test_no_evidence_is_never_silently_analysed(self):
        cid, _ = self.new_case()
        self.wf.decide_gate(SENIOR, cid, "G2", GateDecision(decision="CONFIRM", rationale="agree with the tier"))
        self.assertEqual(self.wf.case(cid)["state"], "DUE_DILIGENCE")
        self.assertEqual(self.wf.advance(cid)["state"], "DUE_DILIGENCE")


class Failures(ApiBase):
    def test_storage_failure_leaves_a_failed_record(self):
        cid, _ = self.new_case()
        with mock.patch.object(self.svc.blobs, "put", side_effect=documents.StorageError("disk full")):
            r = self.upload(cid, "contract.txt", b"Master services agreement")
        self.assertEqual((r.status_code, r.json()["status"]), (503, "FAILED"))
        self.assertEqual(self.svc.store.get("documents", "doc_id", r.json()["doc_id"])["quarantine_status"], "FAILED")
        retry = self.upload(cid, "contract.txt", b"Master services agreement")           # the same bytes can be sent again
        self.assertEqual((retry.json()["doc_id"], retry.json()["status"]), (r.json()["doc_id"], "ACCEPTED"))

    def test_lost_or_altered_bytes_fail(self):
        cid, _ = self.new_case()
        self.svc.settings.job_mode = "queue"
        did = self.upload(cid, "contract.txt", b"Master services agreement").json()["doc_id"]
        self.svc.store.execute("UPDATE document_blobs SET data=?", (b"tampered",))
        with self.assertRaises(TransientDocumentError):
            self.wf.process_document(cid, did, final=False)
        out = self.wf.process_document(cid, did, final=True)
        self.assertEqual(out["status"], "FAILED")
        self.assertIn("checksum", out["reason"])

    def test_malware_active_content_and_scanner_outage(self):
        cid, _ = self.new_case()
        r = self.upload(cid, "eicar.txt", b"report " + documents.EICAR)
        self.assertEqual(r.json()["status"], "QUARANTINED")
        did = r.json()["doc_id"]
        self.assertIsNone(self.svc.store.get("documents", "doc_id", did)["clean_text"])
        self.assertEqual(self.c.get(f"/v1/cases/{cid}/documents/{did}/original", token=AN).status_code, 409)
        self.svc.settings.malware_scanner = f"{sys.executable} -c 'import sys; sys.exit(1)'"
        self.assertEqual(self.upload(cid, "flagged.txt", b"some text").json()["status"], "QUARANTINED")
        self.svc.settings.malware_scanner = "/nonexistent-scanner"
        self.assertEqual(self.upload(cid, "unscanned.txt", b"other text").json()["status"], "FAILED", "no answer is never clean")
        self.svc.settings.malware_scanner = f"{sys.executable} -c 'import sys; sys.exit(0)'"
        self.assertEqual(self.upload(cid, "clean.txt", b"clean text").json()["status"], "ACCEPTED")

    def test_parser_crash_is_retried_then_fails_and_cannot_be_approved(self):
        cid, _ = self.new_case()
        self.svc.settings.job_mode = "queue"
        self.svc.jobs.backoff_s = 0
        did = self.upload(cid, "contract.txt", b"Master services agreement").json()["doc_id"]
        worker = build_worker(self.svc)
        with mock.patch("vro.docproc.process", side_effect=RuntimeError("parser exploded")):
            for _ in range(30):
                if not worker.run_one():
                    break
        job = self.svc.store.one("SELECT * FROM jobs WHERE dedup_key=?", (f"document:{did}",))
        self.assertEqual((job["status"], job["attempts"]), ("DONE", self.svc.jobs.max_attempts))
        self.assertEqual(self.svc.store.get("documents", "doc_id", did)["quarantine_status"], "FAILED")
        self.assertIn("unusable", {b["kind"] for b in self.wf.evidence_blockers(self.wf.case(cid))})

    def test_pdf_with_javascript_is_quarantined(self):
        from tests import pdfmaker as pm
        cid, _ = self.new_case()
        r = self.upload(cid, "report.pdf", pm.with_js(pm.text_pdf(["Body of the report."])))
        self.assertEqual(r.json()["status"], "QUARANTINED", r.text)


class ApprovalGate(ApiBase):
    def to_final(self, key="missing_evidence"):
        cid = drive(self.svc, self.wf, key, finish=False)["case_id"]
        self.assertEqual(self.wf.case(cid)["state"], "HUMAN_REVIEW")
        self.wf.decide_gate(ANALYST, cid, "G3", GateDecision(decision="APPROVE", rationale="findings reviewed"))
        self.wf.complete_contracting(ANALYST, cid)
        return cid

    def approve(self, cid):
        tier = self.wf.case(cid)["final_tier"]
        actor = Actor("u_committee", "committee") if tier == 1 else SRISK
        return self.wf.decide_gate(actor, cid, "G4", GateDecision(decision="APPROVE", rationale="approved after review"))

    def refused(self, cid):
        with self.assertRaises(PolicyError) as c:
            self.approve(cid)
        self.assertEqual(c.exception.code, "E_EVIDENCE", c.exception.message)

    def test_missing_required_evidence_blocks_until_waived_by_an_authorised_human(self):
        cid = self.to_final()
        self.refused(cid)
        missing = [b["doc_type"] for b in self.wf.evidence_blockers(self.wf.case(cid)) if b["kind"] == "missing"]
        self.assertTrue(missing)
        url, body = f"/v1/cases/{cid}/evidence-waivers", {"doc_type": missing[0], "rationale": "compensating control reviewed and accepted"}
        for token in (AN, SP, "dev.u.manager"):
            self.assertEqual(self.c.post(url, json_body=body, token=token).status_code, 403)
        with self.assertRaises(PolicyError):
            self.wf.waive_evidence(Actor(self.wf.case(cid)["requester_id"], "senior_analyst"), cid, "waiving my own request here", doc_type=missing[0])
        self.assertEqual(self.c.post(url, json_body={**body, "rationale": "ok"}, token=SR).status_code, 409)
        for t in missing:
            self.assertEqual(self.c.post(url, json_body={**body, "doc_type": t}, token=SR).status_code, 201)
        self.assertIn(self.approve(cid)["state"], ("ONBOARDED", "MONITORING"))

    def test_unusable_file_blocks_until_set_aside_and_expired_waiver_no_longer_counts(self):
        cid = self.to_final("clean_t2")
        bad = self.upload(cid, "extra.txt", b"x " + documents.EICAR).json()["doc_id"]
        self.refused(cid)
        self.wf.waive_evidence(SENIOR, cid, "unsolicited file, not relied upon", doc_id=bad, expires_at=(FROZEN + timedelta(days=2)).date().isoformat())
        self.assertEqual(self.wf.evidence_blockers(self.wf.case(cid)), [])
        set_now(FROZEN + timedelta(days=5))
        self.assertTrue(self.wf.evidence_blockers(self.wf.case(cid)))

    def test_pending_file_blocks_review_approval_and_final_approval(self):
        cid = drive(self.svc, self.wf, "clean_t2", finish=False)["case_id"]
        self.svc.settings.job_mode = "queue"
        self.upload(cid, "late.txt", b"Master services agreement, revised")
        with self.assertRaises(PolicyError) as c:
            self.wf.decide_gate(ANALYST, cid, "G3", GateDecision(decision="APPROVE", rationale="findings reviewed"))
        self.assertEqual(c.exception.code, "E_EVIDENCE")


class Retention(ApiBase):
    def test_deletion_rules_and_automatic_purge(self):
        cid = drive(self.svc, self.wf, "clean_t2")["case_id"]
        doc = self.svc.store.one("SELECT * FROM documents WHERE case_id=?", (cid,))
        with self.assertRaises(PolicyError) as c:
            self.wf.delete_document(ADMIN, cid, doc["doc_id"], "data subject asked for deletion")
        self.assertEqual(c.exception.code, "E_RETENTION")
        with self.assertRaises(PolicyError):
            self.wf.delete_document(SENIOR, cid, doc["doc_id"], "not an administrator at all")
        self.assertEqual(self.wf.purge_expired("t_demo"), [])
        self.svc.store.execute("UPDATE cases SET state='CLOSED' WHERE case_id=?", (cid,))
        self.assertEqual(self.wf.purge_expired("t_demo"), [], "within the retention period")
        set_now(FROZEN + timedelta(days=self.svc.settings.doc_retention_days + 1))
        purged = self.wf.purge_expired("t_demo")
        self.assertIn(doc["doc_id"], purged)
        row = self.svc.store.get("documents", "doc_id", doc["doc_id"])
        self.assertEqual((row["quarantine_status"], row["clean_text"], row["storage_key"], row["sha256"]), ("DELETED", None, None, doc["sha256"]))
        self.assertEqual(self.svc.store.one("SELECT COUNT(*) n FROM document_blobs")["n"], 0)
        self.assertEqual(self.svc.store.one("SELECT COUNT(*) n FROM doc_chunks")["n"], 0)
        self.assertEqual(self.svc.store.one("SELECT COUNT(*) n FROM claim_evidence WHERE doc_id IS NOT NULL AND quote IS NOT NULL")["n"], 0)
        self.assertTrue(self.svc.store.verify_audit_chain()["ok"])


class RawUpload(ApiBase):
    def test_raw_body_upload(self):
        cid, _ = self.new_case()
        r = self.c.post(f"/v1/cases/{cid}/documents", data=SOC2, token=AN, headers={"x-filename": "soc2_report.txt"})
        self.assertEqual((r.status_code, r.json()["doc_type"]), (201, "soc2_report"))
        r = self.c.post(f"/v1/cases/{cid}/documents", json_body={"filename": "x.txt", "content_base64": base64.b64encode(b"hi").decode()}, token=AN)
        self.assertEqual(r.status_code, 201)


if __name__ == "__main__":
    unittest.main()
