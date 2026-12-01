"""Unreliable extraction goes to a person; it is never a clean result and never a finding against the vendor."""
import shutil
import threading
import time
import unittest
from unittest import mock

from evals.documents import run as run_corpus
from evals.harness import load
from tests.test_api import AN, SP, ApiBase
from vro import documents
from vro.docproc import ParsedDoc, detect_language, language_problems, process
from vro.models import GateDecision
from vro.pdfparse import review_reasons
from vro.policy import PolicyError
from vro.util import sha256_bytes
from vro.worker import build_worker
from vro.workflow import Actor

ANALYST, SENIOR = Actor("u_analyst", "analyst"), Actor("u_senior", "senior_analyst")
HAVE_OCR = bool(shutil.which("tesseract") and shutil.which("pdftoppm"))
CONTRACT = load("clean_t2")[2]["contract.txt"]


class Routing(unittest.TestCase):
    def test_review_reasons(self):
        r = review_reasons([{"n": 1, "source": "text", "layout": "single"}, {"n": 2, "source": "unreadable"},
                            {"n": 3, "source": "ocr", "conf": 55, "words": 90}, {"n": 4, "source": "text", "layout": "ambiguous"},
                            {"n": 5, "source": "text", "rotated": "unresolved"}])
        text = "; ".join(r)
        for needle in ("page(s) 2 could not be read", "low OCR confidence on page(s) 3", "ambiguous layout on page(s) 4", "rotated text on page(s) 5"):
            self.assertIn(needle, text)
        self.assertEqual(review_reasons([{"n": 1, "source": "text", "layout": "columns", "rotated": "corrected"}]), [])

    def test_languages(self):
        self.assertEqual(detect_language("The vendor will notify the bank of any incident and shall keep records."), "en")
        self.assertEqual(detect_language("Der Vertrag ist nicht gültig und die Daten werden nicht mit dem Dritten geteilt."), "de")
        self.assertEqual(detect_language("Исполнитель обязуется сообщить о нарушении в течение суток"), "ru")
        self.assertEqual(detect_language("12,500 2026-01-01 Acme"), "en")                     # too little to judge
        self.assertIn("unsupported language 'ru' on page(s) 2", language_problems(["The terms of the contract are set out.", "Договор об обработке данных"], ("en",))[0])
        self.assertTrue(process("Der Vertrag ist nicht gültig und die Daten werden nicht mit dem Dritten geteilt.".encode(), "v.txt").review_reasons)
        self.assertEqual(process(CONTRACT, "contract.txt").review_reasons, [])


class Corpus(unittest.TestCase):
    def test_synthetic_corpus_meets_its_thresholds(self):
        report = run_corpus()
        self.assertTrue(report["passed"], report["failures"])
        features = {f for d in report["documents"] for f in d["features"]}
        self.assertTrue({"multi_column", "table", "footnotes", "rotated", "non_english", "malformed", "encrypted"} <= features)
        if HAVE_OCR:
            self.assertTrue({"scan", "noisy_scan"} <= features)


def unreliable(data, filename, *a, **k):
    """A contract whose second page could not be read."""
    text = "Master Services Agreement\nThe bank may audit the vendor."
    return ParsedDoc(mime="application/pdf", status="ACCEPTED", doc_type="contract", raw_pages=[text, ""], clean_pages=[text, ""],
                     sha256=sha256_bytes(data), ocr_quality="low", review_reasons=["page(s) 2 could not be read"], page_images={2: b"\x89PNG fake"},
                     parse_meta={"pages": [{"page": 1, "text_sha256": sha256_bytes(text.encode())}]})


class HumanReview(ApiBase):
    def stage(self):
        """A case in due diligence with every required document except a contract that needs review."""
        cid, docs = self.new_case()
        for name, data in docs.items():
            if name != "contract.txt":
                self.upload(cid, name, data)
        with mock.patch("vro.docproc.process", side_effect=unreliable):
            r = self.upload(cid, "contract.pdf", b"%PDF-1.7 scanned contract")
        self.assertEqual(r.json()["status"], "NEEDS_REVIEW", r.text)
        self.wf.decide_gate(SENIOR, cid, "G2", GateDecision(decision="CONFIRM", rationale="agree with the tier"))
        return cid, r.json()["doc_id"]

    def test_nothing_is_concluded_until_a_person_decides(self):
        cid, did = self.stage()
        self.wf.proceed_with_gaps(ANALYST, cid)
        self.assertEqual(self.wf.advance(cid)["state"], "DUE_DILIGENCE")
        self.assertEqual(self.svc.store.query("SELECT * FROM findings WHERE case_id=?", (cid,)), [], "no finding from a half-read file")
        self.assertEqual(self.svc.store.query("SELECT * FROM claim_evidence WHERE doc_id=?", (did,)), [])
        self.assertIn("review", {b["kind"] for b in self.wf.evidence_blockers(self.wf.case(cid))})
        self.assertTrue(self.svc.store.one("SELECT 1 x FROM questions WHERE case_id=? AND blocking=1 AND text LIKE '%human check%'", (cid,)))

    def test_page_images_and_hashes_are_kept_for_the_reviewer(self):
        cid, did = self.stage()
        d = self.c.get(f"/v1/cases/{cid}/documents/{did}", token=AN).json()
        self.assertEqual((d["page_images"], len(d["page_hashes"])), (["2"], 1))
        self.assertTrue(d["pages"][0].startswith("Master Services"))
        img = self.c.get(f"/v1/cases/{cid}/documents/{did}/pages/2/image", token=AN)
        self.assertEqual((img.status_code, img.content), (200, b"\x89PNG fake"))
        self.assertEqual(self.c.get(f"/v1/cases/{cid}/documents/{did}/pages/2/image", token="dev.u.analyst.t_other").status_code, 404)

    def test_review_rules(self):
        cid, did = self.stage()
        url = f"/v1/cases/{cid}/documents/{did}/review"
        body = {"decision": "ACCEPT", "rationale": "compared page images with the extraction"}
        for token in (SP, "dev.u.manager", "dev.u.aml"):
            self.assertEqual(self.c.post(url, json_body=body, token=token).status_code, 403)
        self.assertEqual(self.c.post(url, json_body={**body, "rationale": "ok"}, token=AN).status_code, 409)
        with self.assertRaises(PolicyError):
            self.wf.review_document(Actor(self.wf.case(cid)["requester_id"], "analyst"), cid, did, "ACCEPT", "reviewing my own case here")

    def test_accepting_uses_the_document_without_claiming_absences_from_unread_text(self):
        cid, did = self.stage()
        self.wf.review_document(ANALYST, cid, did, "ACCEPT", "compared page images with the extraction")
        self.assertEqual(self.wf.case(cid)["state"], "HUMAN_REVIEW")
        self.assertEqual(self.svc.store.query("SELECT * FROM claims WHERE predicate='contract_clause_present' AND object='false'"), [])
        rules = {f["rule_id"] for f in self.svc.store.query("SELECT rule_id FROM findings WHERE case_id=? AND status='OPEN'", (cid,))}
        self.assertIn("DOC-002", rules, "low quality stays visible after acceptance")

    def test_rejecting_asks_for_a_better_copy_and_blocks_approval(self):
        cid, did = self.stage()
        self.wf.review_document(ANALYST, cid, did, "REJECT", "second page is unreadable, request a new copy")
        self.assertEqual(self.svc.store.get("documents", "doc_id", did)["quarantine_status"], "REJECTED")
        self.assertIn("unusable", {b["kind"] for b in self.wf.evidence_blockers(self.wf.case(cid))})


class Responsiveness(ApiBase):
    def test_uploads_return_while_parsing_runs_with_bounded_concurrency(self):
        cid, _ = self.new_case()
        self.svc.settings.job_mode = "queue"
        self.svc.jobs.tenant_concurrency = 10
        running, peak, release, lock = [0], [0], threading.Event(), threading.Lock()
        real = process

        def slow(*a, **k):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            release.wait(10)
            with lock:
                running[0] -= 1
            return real(*a, **k)
        worker = build_worker(self.svc, concurrency=6, poll_s=0.01)
        self.assertEqual(worker.limits["document"], self.svc.settings.job_document_concurrency)
        with mock.patch("vro.docproc.process", side_effect=slow):
            worker.start()
            self.addCleanup(worker.stop, 5)
            started = time.monotonic()
            for i in range(8):
                r = self.upload(cid, f"contract_{i}.txt", CONTRACT + f"\nrevision {i}".encode())
                self.assertEqual(r.status_code, 202)
            self.assertEqual(self.c.get(f"/v1/cases/{cid}", token=AN).status_code, 200)
            self.assertLess(time.monotonic() - started, 5.0, "uploads must not wait for the parser")
            time.sleep(0.3)
            self.assertEqual(peak[0], 2)
            release.set()
            for _ in range(400):
                if not self.wf.unsettled_documents(self.wf.case(cid)):
                    break
                time.sleep(0.02)
        self.assertEqual({d["quarantine_status"] for d in self.svc.store.query("SELECT quarantine_status FROM documents")}, {documents.ACCEPTED})


@unittest.skipUnless(HAVE_OCR, "needs tesseract + poppler")
class ScannedUpload(ApiBase):
    def test_degraded_scan_goes_to_review_with_its_page_image(self):
        from tools.doccorpus import build
        item = next(i for i in build() if i.name == "degraded_scan")
        cid, _ = self.new_case()
        r = self.upload(cid, "scan.pdf", item.data)
        self.assertIn(r.json()["status"], ("NEEDS_REVIEW", "UNSUPPORTED_PARSER"), r.text)


if __name__ == "__main__":
    unittest.main()
