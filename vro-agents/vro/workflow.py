"""A0 Orchestrator / case workflow engine. A deterministic state machine (plan §3, §14: T-020/T-021) - the stand-in for Temporal here.

* advance() drives automated steps until a human gate or missing input stops it; every step is idempotent (R6).
* Gates are decided by humans only; role, segregation of duties and hard rules are enforced by PolicyEngine (R1, R3).
* Agents never call this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from . import docproc, documents
from .agents import assess as assess_mod
from .agents import comms, intake as intake_agent, reader, screening_agent, steward, tiering, verifier
from .agents.services import Services
from .models import GateDecision, VendorIntake
from .documents import ScanError, StorageError, admission_problem
from .policy import EMERGENCY_FROM, TRANSITIONS, PolicyError
from .sanctions import ScreeningBlocked
from .util import iso, new_id, now, parse_date, sha256_bytes


@dataclass
class Actor:
    user_id: str
    role: str
    tenant_id: str = "t_demo"


class NotFound(Exception):
    pass


class TransientDocumentError(Exception):
    """Processing may succeed if tried again."""


def case_locked(fn):
    """Serialise mutations of one case (this process via an RLock, other replicas via a Postgres advisory lock). Two humans clicking at once,
    a webhook racing an analyst, or a retried request can no longer interleave state transitions."""
    import functools
    import inspect
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        cid = sig.bind(self, *a, **k).arguments.get("case_id")
        if not cid:
            return fn(self, *a, **k)
        with self.store.advisory_lock(f"case:{cid}"):
            return fn(self, *a, **k)
    return wrapper


class Workflow:
    def __init__(self, svc: Services):
        self.svc = svc
        self.store = svc.store
        self.policy = svc.policy

    # ------------------------------------------------------------------ helpers
    def case(self, case_id: str) -> dict:
        try:
            return self.svc.case(case_id)
        except KeyError:
            raise NotFound(case_id)

    def _scoped(self, case_id: str, actor: Actor) -> dict:
        c = self.case(case_id)
        if c["tenant_id"] != actor.tenant_id:        # tenant isolation: a foreign case looks like it does not exist (GR-009)
            raise NotFound(case_id)
        return c

    def visible(self, case_id: str, actor: Actor) -> dict:
        """A case the actor may read. A case outside the tenant, or someone else's case for a role limited to its own, does not exist."""
        c = self._scoped(case_id, actor)
        if not self.policy.role_can(actor.role, "read"):
            self.policy.require(actor.role, "read_own")
            if c["requester_id"] != actor.user_id:
                raise NotFound(case_id)
        return c

    def _authorised(self, case_id: str, actor: Actor, *permissions: str) -> dict:
        c = self.visible(case_id, actor)
        self.policy.require(actor.role, *permissions)
        return c

    def request_advance(self, actor: Actor, case_id: str) -> dict:
        """A person asking the engine to run. (The engine itself continues after other, separately authorised actions.)"""
        self._authorised(case_id, actor, "case_advance")
        return self._continue(case_id, actor.user_id)

    def _continue(self, case_id: str, by: str = "system:workflow") -> dict:
        """Drive the automated stages: here (inline mode) or through the durable queue (queue mode)."""
        if self.svc.settings.job_mode != "queue":
            return self.advance(case_id)
        case = self.case(case_id)
        self.svc.jobs.submit(case["tenant_id"], "advance", case_id=case_id, requested_by=by, limit=False)
        return case

    def _ctx(self, case: dict, **upd) -> dict:
        ctx = dict(case.get("context") or {})
        ctx.update(upd)
        self.store.update("cases", "case_id", case["case_id"], {"context": ctx, "updated_at": iso(now())})
        return ctx

    def _to(self, case: dict, new: str, actor: str, reason: str = "") -> dict:
        self.policy.check_transition(case["state"], new)
        with self.store.tx():                  # the state change and its audit event are one unit
            return self._write_state(case, new, actor, reason)

    def _write_state(self, case: dict, new: str, actor: str, reason: str) -> None:
        self.store.update("cases", "case_id", case["case_id"], {"state": new, "updated_at": iso(now())})
        self.store.audit(case["tenant_id"], actor, "system" if actor.startswith("system") else "human", "STATE_CHANGE", "case", case["case_id"],
                         {"from": case["state"], "to": new, "reason": reason})
        if new in ("REJECTED",):
            self.store.update("vendor", "vendor_id", case["vendor_id"], {"status": "REJECTED", "updated_at": iso(now())})
        return self.case(case["case_id"])

    def _open_task(self, case: dict, gate: str, payload: dict | None = None) -> str:
        ex = self.store.one("SELECT task_id FROM gate_tasks WHERE case_id=? AND gate=? AND status='OPEN'", (case["case_id"], gate))
        if ex:
            return ex["task_id"]
        tier = case["final_tier"] or case["proposed_tier"]
        tid = new_id("gt_")
        with self.store.tx():
            self.store.insert("gate_tasks", {"task_id": tid, "tenant_id": case["tenant_id"], "case_id": case["case_id"], "gate": gate, "status": "OPEN",
                                             "role_required": self.policy.gate_roles(gate, tier), "created_at": iso(now()),
                                             "due_at": iso(now() + timedelta(hours=self.policy.sla_hours(gate, tier))), "payload": payload or {}})
            self.store.audit(case["tenant_id"], "system:workflow", "system", "GATE_OPENED", "case", case["case_id"], {"gate": gate, "task_id": tid})
        return tid

    def _close_task(self, case_id: str, gate: str, by: str) -> None:
        self.store.execute("UPDATE gate_tasks SET status='DONE' WHERE case_id=? AND gate=? AND status='OPEN'", (case_id, gate))

    def _task(self, case_id: str, gate: str, status: str = "OPEN"):
        return self.store.one("SELECT * FROM gate_tasks WHERE case_id=? AND gate=? AND status=?", (case_id, gate, status))

    def _question(self, case: dict, role: str, text: str, why: str, blocking: bool = False) -> None:
        dup = self.store.one("SELECT 1 x FROM questions WHERE case_id=? AND text=? AND status='OPEN'", (case["case_id"], text))
        if not dup:
            self.store.insert("questions", {"question_id": new_id("q_"), "tenant_id": case["tenant_id"], "case_id": case["case_id"], "to_role": role,
                                            "text": text, "why": why, "blocking": blocking, "options": None, "status": "OPEN", "created_at": iso(now())})

    def open_criticals(self, case_id: str) -> int:
        rows = self.store.query("SELECT * FROM findings WHERE case_id=? AND status='OPEN' AND severity='CRITICAL'", (case_id,))
        n = 0
        for f in rows:
            if f["disposition"] == "REMEDIATED":
                continue
            if f["disposition"] == "ACCEPT_RISK" and f["exception_expires"] and (parse_date(f["exception_expires"]) or now().date()) >= now().date():
                continue
            n += 1
        return n

    # ------------------------------------------------------------------ creation
    def create_case(self, actor: Actor, intake: dict) -> dict:
        if not self.policy.role_can(actor.role, "create_case"):
            raise PolicyError("E_ROLE", f"role '{actor.role}' cannot create cases")
        vi = VendorIntake.model_validate(intake)
        self.store.ensure_tenant(actor.tenant_id, actor.tenant_id)
        vid, cid, ts = new_id("v_"), new_id("case_"), iso(now())
        self.store.insert("vendor", {"vendor_id": vid, "tenant_id": actor.tenant_id, "legal_name": vi.legal_name, "trade_names": vi.trade_names,
                                     "country_iso2": vi.country_iso2, "reg_number": vi.registration_number, "lei": vi.lei, "website": vi.website,
                                     "status": "PROSPECT", "tier": None, "created_at": ts, "updated_at": ts})
        self.store.insert("cases", {"case_id": cid, "tenant_id": actor.tenant_id, "vendor_id": vid, "requester_id": actor.user_id, "state": "NEW",
                                    "intake": vi.model_dump(), "jurisdictions": vi.jurisdictions, "emergency": vi.emergency, "context": {},
                                    "created_at": ts, "updated_at": ts})
        self.store.audit(actor.tenant_id, actor.user_id, "human", "CASE_CREATED", "case", cid, {"vendor": vi.legal_name})
        return self._continue(cid, actor.user_id)

    # ------------------------------------------------------------------ documents
    @case_locked
    def upload_document(self, actor: Actor, case_id: str, filename: str, data: bytes, doc_type: str | None = None) -> dict:
        """Admit, store and register a file. Parsing runs as a queued job in queue mode, otherwise immediately."""
        case = self._scoped(case_id, actor)
        self.policy.require(actor.role, "upload")
        if case["state"] in ("REJECTED", "CLOSED"):
            raise PolicyError("E_STATE", "case is closed")
        problem = admission_problem(data, filename, self.svc.settings.max_upload_bytes)
        if problem:
            self.store.audit(case["tenant_id"], actor.user_id, "human", "DOCUMENT_REJECTED", "case", case_id,
                             {"filename": filename[:200], "reason": problem})
            return {"doc_id": None, "status": "REJECTED", "reason": problem}
        sha = sha256_bytes(data)
        dup = self.store.one("SELECT * FROM documents WHERE vendor_id=? AND sha256=?", (case["vendor_id"], sha))
        if dup and dup["quarantine_status"] not in ("FAILED", documents.DELETED):
            return {"doc_id": dup["doc_id"], "duplicate": True, "doc_type": dup["doc_type"], "status": dup["quarantine_status"]}
        did = dup["doc_id"] if dup else new_id("doc_")
        row = {"doc_type": doc_type or "unknown", "requested_type": doc_type, "filename": filename, "sha256": sha, "size": len(data),
               "quarantine_status": documents.PENDING, "status_reason": None, "uploaded_by": actor.user_id, "uploaded_at": iso(now()),
               "version": 1, "processed": 0}
        try:
            with self.store.tx():                   # bytes, record, audit and job appear together or not at all
                key = self.svc.blobs.put(case["tenant_id"], data)
                if dup:
                    self.store.update("documents", "doc_id", did, {**row, "storage_key": key})
                else:
                    self.store.insert("documents", {"doc_id": did, "tenant_id": case["tenant_id"], "case_id": case_id, "vendor_id": case["vendor_id"],
                                                    "storage_key": key, **row})
                self.store.audit(case["tenant_id"], actor.user_id, "human", "DOCUMENT_UPLOADED", "document", did,
                                 {"filename": filename, "sha256": sha, "size": len(data)})
                if self.svc.settings.job_mode == "queue":
                    self.svc.jobs.submit(case["tenant_id"], "document", case_id=case_id, key=f"document:{did}", requested_by=actor.user_id,
                                         payload={"doc_id": did}, limit=False)
        except StorageError as e:
            reason = str(e)
            if not dup:                             # leave an explicit failed record: it blocks approval until replaced or waived
                self.store.insert("documents", {"doc_id": did, "tenant_id": case["tenant_id"], "case_id": case_id, "vendor_id": case["vendor_id"],
                                                **row, "quarantine_status": "FAILED", "status_reason": reason})
            self.store.audit(case["tenant_id"], actor.user_id, "human", "DOCUMENT_STORAGE_FAILED", "document", did, {"reason": reason})
            return {"doc_id": did, "status": "FAILED", "reason": reason}
        if self.svc.settings.job_mode == "queue":
            return {"doc_id": did, "status": documents.PENDING, "doc_type": row["doc_type"]}
        out = self.process_document(case_id, did, final=True)
        self._continue(case_id, actor.user_id)
        return out

    def process_document(self, case_id: str, doc_id: str, *, final: bool) -> dict:
        """Scan and parse one stored file, exactly once. `final=False` raises on transient failures so the job is retried."""
        case = self.case(case_id)
        doc = self.store.one("SELECT * FROM documents WHERE doc_id=? AND tenant_id=?", (doc_id, case["tenant_id"]))
        if not doc:
            raise NotFound(doc_id)
        if doc["quarantine_status"] != documents.PENDING:
            return self._doc_result(doc)
        pd, status, reason = None, "FAILED", ""
        try:
            data = self.svc.blobs.get(case["tenant_id"], doc["storage_key"], doc["sha256"])
            finding = documents.scan(data, self.svc.settings.malware_scanner)
            if finding:
                status, reason = "QUARANTINED", finding
            else:
                pd = docproc.process(data, doc["filename"], self.svc.settings.max_upload_bytes, self.svc.settings.max_pages, self.svc.settings.pdf_cfg(),
                                     tuple(x.strip() for x in self.svc.settings.analysis_langs.split(",") if x.strip()))
                status, reason = pd.status, pd.reason
                active = sorted({f["kind"] for f in pd.injection_flags} & documents.BLOCKING_ACTIVE)
                if active:
                    status, reason = "QUARANTINED", "active or embedded content: " + ", ".join(active)
                elif pd.parse_meta.get("error_code") in ("timeout", "parser_crashed", "memory_limit", "parser_error"):
                    if not final:
                        raise TransientDocumentError(reason)
                    status = "FAILED"
                elif status == documents.ACCEPTED and pd.review_reasons:
                    status, reason = documents.NEEDS_REVIEW, "; ".join(pd.review_reasons)
        except (StorageError, ScanError) as e:
            if not final:
                raise TransientDocumentError(str(e)) from e
            reason = str(e)
        except TransientDocumentError:
            raise
        except Exception as e:  # noqa: BLE001 - an unexpected parser crash is a failed document, never an accepted one
            if not final:
                raise
            reason = f"processing failed: {type(e).__name__}"
        with self.store.advisory_lock(f"case:{case_id}"), self.store.tx():
            self._record_processed(case_id, doc_id, pd, status, reason)
        return self._doc_result(self.store.get("documents", "doc_id", doc_id))

    def _doc_result(self, d: dict) -> dict:
        out = {"doc_id": d["doc_id"], "status": d["quarantine_status"], "doc_type": d["doc_type"], "supersedes": d["supersedes_doc_id"],
               "flags": [f["kind"] for f in d["injection_flags"] or []]}
        if d["status_reason"]:
            out["reason"] = d["status_reason"]
        return out

    def _record_processed(self, case_id: str, doc_id: str, pd, status: str, reason: str) -> None:
        case = self.case(case_id)
        doc = self.store.get("documents", "doc_id", doc_id)
        if doc["quarantine_status"] != documents.PENDING:
            return                                           # another attempt got there first
        dtype = doc["requested_type"] or (pd.doc_type if pd else "unknown")
        usable = status in (documents.ACCEPTED, documents.NEEDS_REVIEW)
        changes = {"doc_type": dtype, "quarantine_status": status, "status_reason": reason or None, "processed_at": iso(now())}
        if pd:
            meta = dict(pd.parse_meta)
            if pd.page_images:                              # what the reviewer should look at, kept with checksums
                meta["page_images"] = {str(n): {"key": self.svc.blobs.put(case["tenant_id"], png), "sha256": sha256_bytes(png)}
                                       for n, png in pd.page_images.items()}
            changes.update(mime=pd.mime, hidden_text_flag=pd.hidden_text_flag, injection_flags=pd.injection_flags, page_count=len(pd.clean_pages),
                           period_start=iso(pd.period_start), period_end=iso(pd.period_end), valid_until=iso(pd.valid_until),
                           raw_text=pd.raw_text if usable else None, clean_text=pd.clean_text if usable else None, language=pd.language,
                           ocr_quality=pd.ocr_quality, parse_meta=meta)
        self.store.update("documents", "doc_id", doc_id, changes)
        self.store.audit(case["tenant_id"], "system:documents", "system", "DOCUMENT_PROCESSED", "document", doc_id,
                         {"status": status, "reason": reason, "doc_type": dtype, "sha256": doc["sha256"],
                          "flags": [f["kind"] for f in pd.injection_flags] if pd else []})
        if status == documents.NEEDS_REVIEW:
            self._question(case, "analyst", f"'{doc['filename']}' needs a human check before it can be used: {reason}.",
                           "Nothing is concluded from this file, for or against the vendor, until someone confirms or replaces it.", True)
        elif status != documents.ACCEPTED:
            self._question(case, "analyst", f"'{doc['filename']}' could not be used ({reason}). Please provide a clean, readable copy "
                           "(PDF, DOCX, HTML or text).", "Approval is blocked until it is replaced or waived.", False)
        else:
            self._accept(case, self.store.get("documents", "doc_id", doc_id))

    def _accept(self, case: dict, doc: dict) -> None:
        """A document became usable evidence: supersede the older one of its type and reassess if analysis had already run."""
        case_id, dtype = case["case_id"], doc["doc_type"]
        prev = self.store.one("SELECT doc_id FROM documents WHERE vendor_id=? AND doc_type=? AND quarantine_status='ACCEPTED' AND doc_id<>? AND doc_id NOT IN "
                              "(SELECT supersedes_doc_id FROM documents WHERE supersedes_doc_id IS NOT NULL) ORDER BY uploaded_at DESC LIMIT 1",
                              (case["vendor_id"], dtype, doc["doc_id"]))
        if prev:
            self.store.update("documents", "doc_id", doc["doc_id"], {"supersedes_doc_id": prev["doc_id"]})
        # new evidence for a type supersedes the earlier gap claim and old unverified claims
        for g in self.store.query("SELECT claim_id FROM claims WHERE vendor_id=? AND predicate=? AND status IN ('TRUSTED','UNTRUSTED')",
                                  (case["vendor_id"], f"document_missing:{dtype}")):
            self.svc.ledger.set_status(g["claim_id"], "SUPERSEDED", "system:workflow", "document now provided")
        if prev:
            for c in self.store.query("SELECT DISTINCT c.claim_id FROM claims c JOIN claim_evidence e ON e.claim_id=c.claim_id WHERE e.doc_id=? AND c.status='UNTRUSTED'",
                                      (prev["doc_id"],)):
                self.svc.ledger.set_status(c["claim_id"], "SUPERSEDED", "system:workflow", "source document superseded")
            steward.sweep(self.svc, case["tenant_id"], case["vendor_id"])
        # a change after analysis started sends the case back for re-assessment (material-change loop)
        if case["state"] in ("VERIFICATION", "HUMAN_REVIEW") or (case["state"] == "MONITORING" and prev):
            self._close_task(case_id, "G3", "system")
            self._to(self.case(case_id), "ASSESSMENT", "system:workflow", "new or updated evidence received")

    @case_locked
    def review_document(self, actor: Actor, case_id: str, doc_id: str, decision: str, rationale: str) -> dict:
        """A person looked at an unreliable extraction: use it as it is (ACCEPT) or set it aside and ask for a better copy (REJECT)."""
        case = self._authorised(case_id, actor, "document_review")
        self.policy.check_not_requester(actor.user_id, case["requester_id"])
        d = self.store.one("SELECT * FROM documents WHERE doc_id=? AND vendor_id=? AND tenant_id=?", (doc_id, case["vendor_id"], case["tenant_id"]))
        if not d:
            raise NotFound(doc_id)
        if d["quarantine_status"] != documents.NEEDS_REVIEW:
            raise PolicyError("E_STATE", "this document is not waiting for review")
        if decision not in ("ACCEPT", "REJECT"):
            raise PolicyError("E_DECISION", "review accepts ACCEPT or REJECT")
        if len((rationale or "").strip()) < 15:
            raise PolicyError("E_RATIONALE", "a document review needs a substantive written rationale")
        status = documents.ACCEPTED if decision == "ACCEPT" else "REJECTED"
        with self.store.tx():
            self.store.update("documents", "doc_id", doc_id, {"quarantine_status": status,
                                                             "status_reason": f"{decision.lower()}ed by {actor.user_id}: {d['status_reason']}"})
            self.store.audit(case["tenant_id"], actor.user_id, "human", f"DOCUMENT_REVIEW_{decision}", "document", doc_id,
                             {"rationale": rationale.strip(), "reasons": d["status_reason"]})
            if decision == "ACCEPT":
                self._accept(self.case(case_id), self.store.get("documents", "doc_id", doc_id))
        self._continue(case_id, actor.user_id)
        return self._doc_result(self.store.get("documents", "doc_id", doc_id))

    # ------------------------------------------------------------------ evidence readiness
    def unsettled_documents(self, case: dict) -> list[dict]:
        """Files still being processed or waiting for a human check. Analysis waits: nothing may be concluded from a half-read file."""
        return self.store.query("SELECT doc_id, filename, quarantine_status FROM documents WHERE vendor_id=? AND tenant_id=? "
                                "AND quarantine_status IN ('PENDING','NEEDS_REVIEW')", (case["vendor_id"], case["tenant_id"]))

    def evidence_blockers(self, case: dict) -> list[dict]:
        """What stands between this case and a final approval: unprocessed or unusable files, and required evidence neither provided nor waived."""
        today = now().date()
        waived = [w for w in self.store.query("SELECT * FROM evidence_waivers WHERE case_id=?", (case["case_id"],))
                  if not w["expires_at"] or (parse_date(w["expires_at"]) or today) >= today]
        types, ids = {w["doc_type"] for w in waived if w["doc_type"]}, {w["doc_id"] for w in waived if w["doc_id"]}
        out = [{"kind": "pending" if d["quarantine_status"] == documents.PENDING else "review", "doc_id": d["doc_id"],
                "detail": f"'{d['filename']}' " + ("is still being processed" if d["quarantine_status"] == documents.PENDING else "needs a human check")}
               for d in self.unsettled_documents(case)]
        have = {d["doc_type"] for d in self.svc.current_docs(case["tenant_id"], case["vendor_id"])}
        for d in self.store.query("SELECT doc_id, doc_type, filename, quarantine_status, uploaded_at FROM documents WHERE vendor_id=? AND tenant_id=?",
                                  (case["vendor_id"], case["tenant_id"])):
            if d["quarantine_status"] not in documents.UNUSABLE or d["doc_id"] in ids:
                continue
            replaced = d["doc_type"] != "unknown" and self.store.one(
                "SELECT 1 x FROM documents WHERE vendor_id=? AND doc_type=? AND quarantine_status='ACCEPTED' AND uploaded_at>=?",
                (case["vendor_id"], d["doc_type"], d["uploaded_at"]))
            if not replaced:
                out.append({"kind": "unusable", "doc_id": d["doc_id"], "detail": f"'{d['filename']}' is {d['quarantine_status']}"})
        out += [{"kind": "missing", "doc_type": t, "detail": f"required evidence '{t}' has not been provided"}
                for t in self.missing_docs(case) if t not in have and t not in types]
        return out

    @case_locked
    def waive_evidence(self, actor: Actor, case_id: str, rationale: str, doc_type: str | None = None, doc_id: str | None = None,
                       expires_at: str | None = None) -> dict:
        case = self._authorised(case_id, actor, "evidence_waive")
        self.policy.check_not_requester(actor.user_id, case["requester_id"])
        if bool(doc_type) == bool(doc_id):
            raise PolicyError("E_WAIVER", "name exactly one of doc_type (missing evidence) or doc_id (an unusable file)")
        if len((rationale or "").strip()) < 15:
            raise PolicyError("E_RATIONALE", "an evidence waiver needs a substantive written rationale")
        if expires_at and (not parse_date(expires_at) or parse_date(expires_at) <= now().date()):
            raise PolicyError("E_WAIVER", "expires_at must be a future date")
        if doc_type and doc_type not in self.svc.case_plan(case_id)["required_docs"]:
            raise PolicyError("E_WAIVER", f"'{doc_type}' is not required for this case")
        if doc_id:
            d = self.store.one("SELECT quarantine_status FROM documents WHERE doc_id=? AND vendor_id=? AND tenant_id=?",
                               (doc_id, case["vendor_id"], case["tenant_id"]))
            if not d:
                raise NotFound(doc_id)
            if d["quarantine_status"] not in documents.UNUSABLE:
                raise PolicyError("E_WAIVER", "only a rejected, unsupported, quarantined or failed file can be set aside")
        wid = new_id("wv_")
        self.store.insert("evidence_waivers", {"waiver_id": wid, "tenant_id": case["tenant_id"], "case_id": case_id, "doc_type": doc_type,
                                               "doc_id": doc_id, "rationale": rationale.strip(), "waived_by": actor.user_id, "role": actor.role,
                                               "created_at": iso(now()), "expires_at": expires_at})
        self.store.audit(case["tenant_id"], actor.user_id, "human", "EVIDENCE_WAIVED", "case", case_id,
                         {"doc_type": doc_type, "doc_id": doc_id, "rationale": rationale.strip(), "expires_at": expires_at})
        return {"waiver_id": wid, "blockers": self.evidence_blockers(self.case(case_id))}

    # ------------------------------------------------------------------ retention and deletion
    def _purge(self, d: dict, by: str, reason: str) -> None:
        """Remove the content; keep the record, checksum and audit trail."""
        with self.store.tx():
            images = [i["key"] for i in ((d.get("parse_meta") or {}).get("page_images") or {}).values()]
            for key in filter(None, [d["storage_key"], *images]):
                self.svc.blobs.delete(d["tenant_id"], key)
            self.store.execute("DELETE FROM doc_chunks WHERE doc_id=? AND tenant_id=?", (d["doc_id"], d["tenant_id"]))
            self.store.execute("UPDATE claim_evidence SET quote=NULL WHERE doc_id=?", (d["doc_id"],))
            self.store.update("documents", "doc_id", d["doc_id"], {"quarantine_status": documents.DELETED, "status_reason": reason, "storage_key": None,
                                                                  "raw_text": None, "clean_text": None, "parse_meta": None, "injection_flags": []})
            self.store.audit(d["tenant_id"], by, "system" if by.startswith("system") else "human", "DOCUMENT_DELETED", "document", d["doc_id"],
                             {"reason": reason, "sha256": d["sha256"]})

    @case_locked
    def delete_document(self, actor: Actor, case_id: str, doc_id: str, rationale: str) -> dict:
        case = self._authorised(case_id, actor, "document_delete")
        d = self.store.one("SELECT * FROM documents WHERE doc_id=? AND vendor_id=? AND tenant_id=?", (doc_id, case["vendor_id"], case["tenant_id"]))
        if not d:
            raise NotFound(doc_id)
        if len((rationale or "").strip()) < 15:
            raise PolicyError("E_RATIONALE", "deletion needs a substantive written rationale")
        open_cases = self.store.query("SELECT state FROM cases WHERE vendor_id=? AND tenant_id=? AND state NOT IN ('REJECTED','CLOSED')",
                                      (case["vendor_id"], case["tenant_id"]))
        if open_cases and d["quarantine_status"] not in documents.UNUSABLE:
            raise PolicyError("E_RETENTION", "evidence of a live case cannot be deleted; only unusable files can")
        self._purge(d, actor.user_id, rationale.strip())
        return {"doc_id": doc_id, "status": documents.DELETED}

    def purge_expired(self, tenant_id: str) -> list[str]:
        cutoff = iso(now() - timedelta(days=self.svc.settings.doc_retention_days))
        rows = self.store.query(
            "SELECT d.* FROM documents d WHERE d.tenant_id=? AND d.quarantine_status<>'DELETED' "
            "AND EXISTS (SELECT 1 FROM cases c WHERE c.vendor_id=d.vendor_id AND c.tenant_id=d.tenant_id) "
            "AND NOT EXISTS (SELECT 1 FROM cases c WHERE c.vendor_id=d.vendor_id AND c.tenant_id=d.tenant_id "
            "AND (c.state NOT IN ('REJECTED','CLOSED') OR c.updated_at>?))", (tenant_id, cutoff))
        for d in rows:
            self._purge(d, "system:retention", f"retention period of {self.svc.settings.doc_retention_days} days expired")
        return [d["doc_id"] for d in rows]

    # ------------------------------------------------------------------ engine
    @case_locked
    def advance(self, case_id: str) -> dict:
        """Run automated stages until a person or missing input is needed. The case is locked per stage, not for the whole run, so people can
        act between stages. Safe to repeat after a crash at any point."""
        for _ in range(25):
            with self.store.advisory_lock(f"case:{case_id}"):
                case = self.case(case_id)
                fn = getattr(self, "_st_" + case["state"].lower(), None)
                if not fn or not fn(case):
                    break
        return self.case(case_id)

    def _st_new(self, case):
        res = intake_agent.run(self.svc, case)["resolution"]
        self._ctx(case, resolution=res)
        top = (res.get("candidates") or [None])[0] if isinstance(res, dict) else None
        if res.get("decision") == "AUTO_LINK" and top:
            self._link(case, top["vendor_id"], "system:A1")
        elif res.get("decision") == "HUMAN_CONFIRM":
            self._open_task(case, "G0", {"candidates": res.get("candidates", [])[:3]})
        self._to(case, "INTAKE_REVIEW", "system:workflow")
        return True

    def _link(self, case: dict, vendor_id: str, by: str) -> None:
        old = case["vendor_id"]
        if vendor_id == old:
            return
        self.store.update("cases", "case_id", case["case_id"], {"vendor_id": vendor_id})
        self.store.execute("DELETE FROM vendor WHERE vendor_id=? AND tenant_id=?", (old, case["tenant_id"]))
        self.store.audit(case["tenant_id"], by, "system", "ENTITY_LINKED", "case", case["case_id"], {"from": old, "to": vendor_id})

    def _st_intake_review(self, case):
        if self._task(case["case_id"], "G0"):
            return False
        self._to(case, "SCREENING", "system:workflow")
        return True

    def _st_screening(self, case):
        try:
            screening_agent.run(self.svc, case)
        except ScreeningBlocked as e:
            self._block_screening(case, e.reasons)
            return False
        n = screening_agent.unresolved(self.svc, case["case_id"])
        if n > 0:
            self._open_task(case, "G1", {"potential_matches": n})
            self._to(case, "HUMAN_SCREEN_REVIEW", "system:workflow", f"{n} potential match(es)")
        else:
            self.policy.check_screening_to_tiering(0)
            self._to(case, "TIERING", "system:workflow", "no potential matches")
        return True

    def _st_human_screen_review(self, case):
        n = screening_agent.unresolved(self.svc, case["case_id"])
        if n > 0:
            return False
        if screening_agent.confirmed(self.svc, case["case_id"]):
            self._close_task(case["case_id"], "G1", "system")
            self._to(case, "REJECTED", "system:workflow", "sanctions match confirmed by AML")
            return False
        self.policy.check_screening_to_tiering(n)
        self._close_task(case["case_id"], "G1", "system")
        self._to(case, "TIERING", "system:workflow", "all matches dispositioned")
        return True

    # ------------------------------------------------------------------ screening integrity
    def _block_screening(self, case: dict, reasons: list[str]) -> None:
        """Make a blocked screening visible: on the case, in the audit log (once per distinct reason set) and as a question for AML."""
        current = self.case(case["case_id"])
        if (current.get("context") or {}).get("screening_blocked") != reasons:
            self._ctx(current, screening_blocked=reasons)
            self.store.audit(case["tenant_id"], "system:workflow", "system", "SCREENING_BLOCKED", "case", case["case_id"], {"reasons": reasons})
            self._question(case, "aml", "Sanctions screening is blocked: " + "; ".join(reasons),
                           "The case cannot be approved until an administrator restores a valid, current list.", True)

    def ensure_current_screening(self, case: dict) -> None:
        """Precondition of every approval: all required lists healthy, case screened against the versions now in force, nothing open."""
        cid = case["case_id"]
        try:
            self.svc.sanctions.lists()
            ctx = self.case(cid).get("context") or {}
            if ctx.get("screening_blocked") or (ctx.get("screening") or {}).get("versions") != self.svc.sanctions.current_versions():
                self._rescreen(self.case(cid))
        except ScreeningBlocked as e:
            self._block_screening(case, e.reasons)
            raise PolicyError("E_SCREENING_BLOCKED", str(e))
        if screening_agent.unresolved(self.svc, cid) > 0:
            raise PolicyError("E_SANCTIONS_UNRESOLVED", "approval is forbidden while a potential sanctions match is unresolved")
        if screening_agent.confirmed(self.svc, cid):
            raise PolicyError("E_SANCTIONS_MATCH", "a confirmed sanctions match forbids approval")

    def ensure_evidence(self, case: dict, *, final: bool) -> None:
        """Final approval needs every required document processed or waived; earlier approvals must not run past files still in flight."""
        blockers = [b for b in self.evidence_blockers(case) if final or b["kind"] in ("pending", "review")]
        if blockers:
            raise PolicyError("E_EVIDENCE", "approval is blocked: " + "; ".join(b["detail"] for b in blockers[:8]))

    def _rescreen(self, case: dict) -> bool:
        """Re-screen a case. Past the screening stage, opens a G1 review task when a human decision is (again) needed."""
        cid = case["case_id"]
        out = screening_agent.run(self.svc, case)
        n = screening_agent.unresolved(self.svc, cid)
        stale = out.get("stale_decisions", [])
        if (n or stale) and case["state"] not in ("SCREENING", "HUMAN_SCREEN_REVIEW"):
            provenance = {"reason": "sanctions list update", "potential_matches": n, "list_versions": out.get("versions"), "stale_decisions": stale}
            self.store.audit(case["tenant_id"], "system:workflow", "system", "SCREENING_REVIEW_REQUIRED", "case", cid, provenance)
            if n and not self._task(cid, "G1"):
                self._open_task(case, "G1", provenance)
            elif not n:
                self._question(case, "aml", "A sanctions list update invalidated an earlier decision (the entry changed or was delisted).",
                               f"Review the screening history. Stale decisions: {', '.join(stale)}", False)
        return n > 0

    # ------------------------------------------------------------------ model integrity
    def llm_degradations(self, case_id: str) -> list[dict]:
        """Places where a backup or templated answer stood in for the configured model."""
        return self.store.query("SELECT task, provider, status, reason, created_at FROM llm_calls WHERE case_id=? AND (degraded=1 OR fallback=1) "
                                "ORDER BY created_at", (case_id,))

    # ------------------------------------------------------------------ policy integrity
    def _policy_ready(self, case: dict) -> bool:
        """Automated stages that decide something wait, visibly, while the policy is not approved."""
        self.svc.refresh_policy()
        problems = self.svc.policy_problems() + self.svc.gateway.release_problems()
        current = self.case(case["case_id"])
        context = current.get("context") or {}
        if problems:
            if not context.get("policy_blocked"):
                self._ctx(current, policy_blocked=problems[:20])
                self.store.audit(case["tenant_id"], "system:workflow", "system", "POLICY_BLOCKED", "case", case["case_id"], {"problems": problems[:20]})
            return False
        if context.get("policy_blocked"):
            context.pop("policy_blocked")
            self.store.update("cases", "case_id", case["case_id"], {"context": context})
        return True

    def ensure_policy(self) -> None:
        self.svc.refresh_policy()
        if problems := self.svc.policy_problems():
            raise PolicyError("E_POLICY_UNAPPROVED", "the policy may not be used for decisions: " + "; ".join(problems[:5]))

    def ensure_assessed_under_current_policy(self, case: dict, actor: Actor) -> None:
        """A decision may rest only on an assessment made under the policy in force. Otherwise the case is tiered and assessed again."""
        a = self.store.one("SELECT policy_version FROM assessments WHERE case_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (case["case_id"],))
        if not a or not a["policy_version"] or a["policy_version"] == self.svc.policy.version:
            return
        for gate in ("G2", "G3", "G4"):
            self._close_task(case["case_id"], gate, "system")
        with self.store.tx():
            self.store.update("cases", "case_id", case["case_id"], {"final_tier": None, "preparer_id": None})
            self._to(self.case(case["case_id"]), "TIERING", "system:workflow", f"policy changed from {a['policy_version']} to {self.svc.policy.version}")
        self._continue(case["case_id"], actor.user_id)
        raise PolicyError("E_POLICY_CHANGED", "the policy changed after this case was assessed; it is being tiered and assessed again")

    def _st_tiering(self, case):
        if not self._policy_ready(case):
            return False
        tp = tiering.run(self.svc, case)
        case = self.case(case["case_id"])
        if case["final_tier"] is None:
            if tp["tier"] in self.policy.gates["requires_g2_tiers"]:
                self._open_task(case, "G2", {"proposal": tp})
                return False
            self.store.update("cases", "case_id", case["case_id"], {"final_tier": tp["tier"]})
        case = self.case(case["case_id"])
        self.store.update("vendor", "vendor_id", case["vendor_id"], {"tier": case["final_tier"], "updated_at": iso(now())})
        self._to(case, "DUE_DILIGENCE", "system:workflow", f"tier T{case['final_tier']}")
        return True

    def missing_docs(self, case: dict) -> list[str]:
        plan = self.svc.case_plan(case["case_id"])
        have = {d["doc_type"] for d in self.svc.current_docs(case["tenant_id"], case["vendor_id"])}
        return [d for d in plan["required_docs"] if d not in have]

    def _st_due_diligence(self, case):
        if self.unsettled_documents(case):
            return False                                  # wait: the evidence is on its way
        missing = self.missing_docs(case)
        ctx = case.get("context") or {}
        if missing and not ctx.get("proceed_with_gaps"):
            if sorted(ctx.get("drafted_for", [])) != sorted(missing):
                comms.draft_document_request(self.svc, case, missing)
                self._ctx(case, drafted_for=missing)
            return False
        self._to(case, "ASSESSMENT", "system:workflow", "evidence complete" if not missing else "proceeding with documented gaps")
        return True

    def _st_assessment(self, case):
        if self.unsettled_documents(case) or not self._policy_ready(case):
            return False
        reader.run(self.svc, case)
        steward.sweep(self.svc, case["tenant_id"], case["vendor_id"])
        for c in self.svc.ledger.get_claims(case["tenant_id"], case["vendor_id"], status="STALE"):     # correction in the flow of work
            self.svc.ledger.verify_claim(case["tenant_id"], c["claim_id"])
        self._to(case, "VERIFICATION", "system:workflow")
        return True

    def _st_verification(self, case):
        if self.unsettled_documents(case) or not self._policy_ready(case):
            return False
        v = verifier.run(self.svc, case)
        pending = (self.case(case["case_id"]).get("context") or {}).get("pending_assessment")
        row = pending and self.store.get("assessments", "assessment_id", pending)
        if row:                      # an earlier attempt committed the assessment and was interrupted: do not assess twice
            a = {"assessment_id": pending, "residual": row["residual"], "missing_docs": self.missing_docs(case)}
        else:
            a = assess_mod.assess(self.svc, case, "final",
                                  on_commit=lambda aid: self._ctx(self.case(case["case_id"]), pending_assessment=aid))
        if v.get("refuted"):
            self._question(case, "analyst", f"{v['refuted']} extracted claim(s) failed independent verification and were excluded from scoring.",
                           "Excluded claims count as missing evidence (zero coverage).", False)
        if a["missing_docs"]:
            comms.draft_document_request(self.svc, case, a["missing_docs"])
        crit = [dict(f) for f in self.store.query("SELECT * FROM findings WHERE case_id=? AND status='OPEN' AND severity IN ('CRITICAL','HIGH')", (case["case_id"],))]
        if crit:
            comms.draft_remediation(self.svc, case, crit)
        with self.store.tx():
            self._open_task(case, "G3", {"assessment_id": a["assessment_id"]})
            ctx = dict(self.case(case["case_id"]).get("context") or {})
            ctx.pop("pending_assessment", None)
            self.store.update("cases", "case_id", case["case_id"], {"context": ctx})
            self._to(case, "HUMAN_REVIEW", "system:workflow", f"residual {a['residual']['band']}")
        return True

    def _st_onboarded(self, case):
        self.store.update("vendor", "vendor_id", case["vendor_id"], {"status": "ONBOARDED", "tier": case["final_tier"], "updated_at": iso(now())})
        self._to(case, "MONITORING", "system:workflow")
        return False

    # ------------------------------------------------------------------ gates (humans only)
    def _decide(self, case: dict, gate: str, actor: Actor, d: GateDecision) -> None:
        tier = case["final_tier"] or case["proposed_tier"]
        if not self.policy.role_can(actor.role, f"gate:{self.policy.gate_name(gate, tier)}") and gate not in ("G1",):
            pass  # gate_roles is authoritative
        self.policy.check_gate_actor(gate, tier, actor.role)
        self.store.insert("approvals", {"approval_id": new_id("ap_"), "tenant_id": case["tenant_id"], "case_id": case["case_id"], "gate": gate,
                                        "approver_id": actor.user_id, "decision": d.decision, "conditions": d.conditions, "rationale": d.rationale,
                                        "decided_at": iso(now()), "policy_version": self.svc.policy.version})
        self.svc.governance.record_version(self.policy.snapshot, "system:decision")
        self.store.audit(case["tenant_id"], actor.user_id, "human", f"GATE_{gate}_{d.decision}", "case", case["case_id"],
                         {"role": actor.role, "rationale": d.rationale, "conditions": d.conditions, "policy_version": self.svc.policy.version,
                          "reason_code": d.reason_code,
                          "scoring_version": self.svc.scoring.version})

    @case_locked
    def decide_gate(self, actor: Actor, case_id: str, gate: str, d: GateDecision) -> dict:
        case = self._scoped(case_id, actor)
        gate = gate.upper()
        if gate == "G2" and d.decision in ("CONFIRM", "OVERRIDE"):
            self.ensure_policy()
        if gate in ("G2", "G3"):
            self.policy.check_not_requester(actor.user_id, case["requester_id"])
        if gate == "G4":
            gate = "G4"
        handler = {"G0": self._g0, "G2": self._g2, "G3": self._g3, "G4": self._g4}.get(gate)
        if not handler:
            raise PolicyError("E_GATE", f"gate {gate} cannot be decided here (G1 uses decide_screening, GX uses request_emergency)")
        if gate in ("G3", "G4") and d.decision == "APPROVE":      # G2 confirms a tier; it does not approve the vendor
            self.policy.check_gate_actor(gate, case["final_tier"] or case["proposed_tier"], actor.role)
            self.ensure_current_screening(case)
            case = self.case(case_id)
            self.ensure_evidence(case, final=gate == "G4")
            self.ensure_policy()
            self.ensure_assessed_under_current_policy(case, actor)
        handler(case, actor, d)
        return self._continue(case_id, actor.user_id)

    def _g0(self, case, actor, d):
        if case["state"] != "INTAKE_REVIEW" or not self._task(case["case_id"], "G0"):
            raise PolicyError("E_STATE", "no open G0 task")
        if d.decision == "CONFIRM" and d.subject and d.subject != case["vendor_id"]:
            # the id comes from the client: it must be a vendor of this tenant, or a case could be linked to another tenant's records
            if not self.store.one("SELECT 1 x FROM vendor WHERE vendor_id=? AND tenant_id=?", (d.subject, case["tenant_id"])):
                raise NotFound(d.subject)
        self._decide(case, "G0", actor, d)
        if d.decision == "CONFIRM" and d.subject:
            self._link(case, d.subject, actor.user_id)
        elif d.decision not in ("REJECT", "CONFIRM"):
            raise PolicyError("E_DECISION", "G0 accepts CONFIRM (subject=existing vendor id) or REJECT (treat as a new vendor)")
        self._close_task(case["case_id"], "G0", actor.user_id)

    def _g2(self, case, actor, d):
        if case["state"] != "TIERING" or not self._task(case["case_id"], "G2"):
            raise PolicyError("E_STATE", "no open G2 task")
        self._decide(case, "G2", actor, d)
        if d.decision == "CONFIRM":
            tier = case["proposed_tier"]
        elif d.decision == "OVERRIDE" and d.override_tier:
            tier = d.override_tier
            if len(d.rationale.strip()) < 15:
                raise PolicyError("E_RATIONALE", "a tier override needs a substantive rationale")
        else:
            raise PolicyError("E_DECISION", "G2 accepts CONFIRM or OVERRIDE(with override_tier)")
        self.store.update("cases", "case_id", case["case_id"], {"final_tier": tier})
        self._close_task(case["case_id"], "G2", actor.user_id)

    def _g3(self, case, actor, d):
        if case["state"] != "HUMAN_REVIEW":
            raise PolicyError("E_STATE", "case is not in HUMAN_REVIEW")
        if d.decision == "APPROVE" and d.reason_code != "ACKNOWLEDGE_DEGRADED" and (bad := self.llm_degradations(case["case_id"])):
            raise PolicyError("E_DEGRADED", f"{len(bad)} model answer(s) were replaced by backup or templated output ({bad[-1]['task']}); "
                                            "review them and approve with reason_code ACKNOWLEDGE_DEGRADED")
        self._decide(case, "G3", actor, d)
        if d.decision == "APPROVE":
            self.policy.check_can_approve(self.open_criticals(case["case_id"]))
            self.store.update("cases", "case_id", case["case_id"], {"preparer_id": actor.user_id})
            self._close_task(case["case_id"], "G3", actor.user_id)
            self._to(self.case(case["case_id"]), "CONTRACTING", actor.user_id, "findings reviewed")
        elif d.decision == "REJECT":
            self._close_task(case["case_id"], "G3", actor.user_id)
            self._to(case, "REJECTED", actor.user_id, d.rationale)
        elif d.decision == "REQUEST_REWORK":
            self._close_task(case["case_id"], "G3", actor.user_id)
            self._to(case, "ASSESSMENT", actor.user_id, "reviewer requested rework")
        else:
            raise PolicyError("E_DECISION", "G3 accepts APPROVE, REJECT or REQUEST_REWORK")

    @case_locked
    def complete_contracting(self, actor: Actor, case_id: str, note: str = "contract negotiated") -> dict:
        case = self._scoped(case_id, actor)
        self.policy.require(actor.role, "contracting")
        if case["state"] != "CONTRACTING":
            raise PolicyError("E_STATE", "case is not in CONTRACTING")
        self.ensure_current_screening(case)
        self.ensure_policy()
        self.ensure_assessed_under_current_policy(case, actor)
        self.store.audit(case["tenant_id"], actor.user_id, "human", "CONTRACTING_COMPLETE", "case", case_id, {"note": note})
        self._to(case, "FINAL_APPROVAL", actor.user_id, note)
        self._open_task(self.case(case_id), "G4", {})
        return self._continue(case_id, actor.user_id)

    def _g4(self, case, actor, d):
        if case["state"] != "FINAL_APPROVAL":
            raise PolicyError("E_STATE", "case is not in FINAL_APPROVAL")
        if d.decision == "REJECT":
            self._decide(case, "G4", actor, d)
            self._close_task(case["case_id"], "G4", actor.user_id)
            self._to(case, "REJECTED", actor.user_id, d.rationale)
            return
        if d.decision != "APPROVE":
            raise PolicyError("E_DECISION", "G4 accepts APPROVE or REJECT")
        self.policy.check_gate_actor("G4", case["final_tier"], actor.role)
        self.policy.check_sod(actor.user_id, case["requester_id"], case["preparer_id"])
        self.policy.check_can_approve(self.open_criticals(case["case_id"]))
        if d.conditions or d.expires_at:
            exp = parse_date(d.expires_at) if d.expires_at else None
            if not exp:
                raise PolicyError("E_CONDITIONAL_EXPIRY", "a conditional approval needs expires_at")
            self.policy.check_conditional_expiry((exp - now().date()).days)
            self.store.update("cases", "case_id", case["case_id"], {"conditional_expires": iso(exp)})
        self._decide(case, "G4", actor, d)
        self._close_task(case["case_id"], "G4", actor.user_id)
        self._to(case, "ONBOARDED", actor.user_id, "final approval")

    # G1: per-subject screening disposition by AML. Agents only recommended (R3).
    @case_locked
    def decide_screening(self, actor: Actor, case_id: str, screening_id: str, decision: str, rationale: str) -> dict:
        case = self._scoped(case_id, actor)
        self.policy.check_gate_actor("G1", case["final_tier"], actor.role)
        self.policy.check_not_requester(actor.user_id, case["requester_id"])
        if decision not in ("CLEAR", "CONFIRM_MATCH"):
            raise PolicyError("E_DECISION", "G1 accepts CLEAR or CONFIRM_MATCH")
        if len(rationale.strip()) < 10:
            raise PolicyError("E_RATIONALE", "a screening disposition needs a written rationale")
        row = self.store.one("SELECT * FROM screening_results WHERE screening_id=? AND case_id=?", (screening_id, case_id))
        if not row:
            raise NotFound(screening_id)
        if row["human_disposition"]:
            raise PolicyError("E_STATE", "already dispositioned")
        if row["superseded_at"]:
            raise PolicyError("E_STATE", "this result was superseded by a newer screening")
        self.store.update("screening_results", "screening_id", screening_id, {"human_disposition": decision, "dispositioned_by": actor.user_id, "rationale": rationale})
        self.store.insert("approvals", {"approval_id": new_id("ap_"), "tenant_id": case["tenant_id"], "case_id": case_id, "gate": "G1",
                                        "approver_id": actor.user_id, "decision": decision, "conditions": [], "rationale": rationale, "decided_at": iso(now())})
        self.store.audit(case["tenant_id"], actor.user_id, "human", f"G1_{decision}", "screening", screening_id,
                         {"subject": row["subject_name"], "match": row["match_name"], "score": row["score"], "rationale": rationale,
                          "list": row["list_name"], "list_version": row["list_version"]})
        if case["state"] not in ("SCREENING", "HUMAN_SCREEN_REVIEW"):          # a review raised by a list update on a later-stage case
            if decision == "CONFIRM_MATCH":
                self._close_task(case_id, "G1", actor.user_id)
                self.store.update("vendor", "vendor_id", case["vendor_id"], {"status": "SUSPENDED", "updated_at": iso(now())})
                self.store.audit(case["tenant_id"], actor.user_id, "human", "VENDOR_SUSPENDED", "case", case_id, {"reason": "confirmed sanctions match"})
                if "REJECTED" in TRANSITIONS.get(case["state"], set()):
                    self._to(self.case(case_id), "REJECTED", actor.user_id, "sanctions match confirmed by AML")
            elif screening_agent.unresolved(self.svc, case_id) == 0:
                self._close_task(case_id, "G1", actor.user_id)
        return self._continue(case_id, actor.user_id)

    # Emergency conditional approval (GX): head of TPRM only, sanctions must be resolved, <=30 days.
    @case_locked
    def request_emergency(self, actor: Actor, case_id: str, d: GateDecision) -> dict:
        case = self._scoped(case_id, actor)
        self.policy.check_gate_actor("GX", case["final_tier"], actor.role)
        if not case["emergency"]:
            raise PolicyError("E_EMERGENCY", "case was not raised as an emergency")
        if case["state"] not in EMERGENCY_FROM:
            raise PolicyError("E_EMERGENCY", f"emergency approval is not available in state {case['state']}")
        self.ensure_current_screening(case)
        self.ensure_policy()
        case = self.case(case_id)
        # an emergency approval may precede missing evidence (it is time-boxed and recorded), never a file that is unread or unusable
        blockers = [b for b in self.evidence_blockers(case) if b["kind"] != "missing"]
        if blockers:
            raise PolicyError("E_EVIDENCE", "approval is blocked: " + "; ".join(b["detail"] for b in blockers[:8]))
        if d.decision != "APPROVE" or not d.expires_at:
            raise PolicyError("E_EMERGENCY", "GX needs decision=APPROVE and expires_at (<=30 days)")
        exp = parse_date(d.expires_at)
        self.policy.check_conditional_expiry((exp - now().date()).days)
        self.policy.check_sod(actor.user_id, case["requester_id"], case["preparer_id"])
        self._decide(case, "GX", actor, d)
        self.store.update("cases", "case_id", case_id, {"conditional_expires": iso(exp)})
        self.store.update("vendor", "vendor_id", case["vendor_id"], {"status": "CONDITIONAL", "updated_at": iso(now())})
        self._ctx(case, emergency_approved=True)
        return self._continue(case_id, actor.user_id)

    # ------------------------------------------------------------------ findings / questions / feedback
    @case_locked
    def disposition_finding(self, actor: Actor, case_id: str, finding_id: str, action: str, rationale: str, expires_at: str | None = None) -> dict:
        case = self._authorised(case_id, actor, "finding_disposition")
        self.policy.check_not_requester(actor.user_id, case["requester_id"])
        f = self.store.one("SELECT * FROM findings WHERE finding_id=? AND case_id=?", (finding_id, case_id))
        if not f:
            raise NotFound(finding_id)
        if action not in ("REMEDIATED", "ACCEPT_RISK"):
            raise PolicyError("E_DECISION", "finding disposition must be REMEDIATED or ACCEPT_RISK")
        if action == "ACCEPT_RISK":
            if f["severity"] in ("CRITICAL", "HIGH") and not self.policy.role_can(actor.role, "accept_high_risk"):
                raise PolicyError("E_ROLE", "accepting a HIGH/CRITICAL risk needs senior_risk or committee")
            if not expires_at or not parse_date(expires_at) or parse_date(expires_at) <= now().date():
                raise PolicyError("E_EXCEPTION_EXPIRY", "a risk exception needs a future expiry date")
        if len(rationale.strip()) < 10:
            raise PolicyError("E_RATIONALE", "a disposition needs a written rationale")
        self.store.update("findings", "finding_id", finding_id, {"disposition": action, "disposition_by": actor.user_id, "exception_expires": expires_at})
        self.store.audit(case["tenant_id"], actor.user_id, "human", f"FINDING_{action}", "finding", finding_id, {"rationale": rationale, "expires_at": expires_at})
        return self.store.get("findings", "finding_id", finding_id)

    @case_locked
    def dispute_finding(self, actor: Actor, case_id: str, finding_id: str, reason: str) -> dict:
        case = self._authorised(case_id, actor, "finding_dispute")
        f = self.store.one("SELECT * FROM findings WHERE finding_id=? AND case_id=?", (finding_id, case_id))
        if not f:
            raise NotFound(finding_id)
        self.store.update("findings", "finding_id", finding_id, {"disputed": 1, "disputed_by": actor.user_id, "disputed_reason": reason})
        self.store.insert("feedback", {"feedback_id": new_id("fb_"), "tenant_id": case["tenant_id"], "case_id": case_id, "kind": "finding_dispute",
                                       "ref": finding_id, "note": reason, "user": actor.user_id, "created_at": iso(now())})
        self.store.audit(case["tenant_id"], actor.user_id, "human", "FINDING_DISPUTED", "finding", finding_id, {"reason": reason})
        return self.store.get("findings", "finding_id", finding_id)

    @case_locked
    def answer_question(self, actor: Actor, case_id: str, question_id: str, answer: str) -> dict:
        case = self._authorised(case_id, actor, "answer_question", "answer_sponsor_question", "answer_addressed")
        q = self.store.one("SELECT * FROM questions WHERE question_id=? AND case_id=?", (question_id, case_id))
        if not q:
            raise NotFound(question_id)
        addressed = q["to_role"] == actor.role and (self.policy.role_can(actor.role, "answer_addressed")
                                                    or self.policy.role_can(actor.role, "answer_sponsor_question"))
        if not (self.policy.role_can(actor.role, "answer_question") or addressed):
            raise PolicyError("E_ROLE", f"this question is addressed to '{q['to_role']}'")
        self.store.update("questions", "question_id", question_id, {"status": "ANSWERED", "answer": answer, "answered_by": actor.user_id})
        self.store.audit(case["tenant_id"], actor.user_id, "human", "QUESTION_ANSWERED", "question", question_id, {})
        return self.store.get("questions", "question_id", question_id)

    @case_locked
    def proceed_with_gaps(self, actor: Actor, case_id: str) -> dict:
        case = self._authorised(case_id, actor, "case_advance")
        self._ctx(case, proceed_with_gaps=True)
        self.store.audit(case["tenant_id"], actor.user_id, "human", "PROCEED_WITH_GAPS", "case", case_id, {"missing": self.missing_docs(case)})
        return self._continue(case_id, actor.user_id)

    @case_locked
    def hold(self, actor: Actor, case_id: str, reason: str) -> dict:
        case = self._authorised(case_id, actor, "case_hold")
        self._to(case, "ON_HOLD", actor.user_id, reason)
        self.store.update("cases", "case_id", case_id, {"hold_reason": reason})
        self._ctx(self.case(case_id), held_from=case["state"])
        return self.case(case_id)

    @case_locked
    def resume(self, actor: Actor, case_id: str, to: str | None = None) -> dict:
        case = self._authorised(case_id, actor, "case_hold")
        held_from = (case.get("context") or {}).get("held_from")
        if to and to != held_from:                 # resuming anywhere else would skip intake review, screening or tiering
            raise PolicyError("E_STATE", f"a held case resumes at the stage it was held from ({held_from})")
        to = held_from or "INTAKE_REVIEW"
        self._to(case, to, actor.user_id, "resumed")
        return self._continue(case_id, actor.user_id)

    # ------------------------------------------------------------------ continuous monitoring / sweeps
    @case_locked
    def material_change(self, actor: Actor, case_id: str, kind: str) -> dict:
        case = self._authorised(case_id, actor, "material_change")
        self.svc.ledger.on_material_change(case["tenant_id"], case["vendor_id"], kind)
        if case["state"] in ("MONITORING", "HUMAN_REVIEW", "VERIFICATION"):
            self._close_task(case_id, "G3", "system")
            self._to(case, "ASSESSMENT", "system:workflow", f"material change: {kind}")
        self.store.audit(case["tenant_id"], actor.user_id, "human", "MATERIAL_CHANGE", "case", case_id, {"kind": kind})
        return self._continue(case_id, actor.user_id)

    def rescreen_active(self, tenant_id: str) -> list[str]:
        """A list changed (or was restored): re-screen every live case of the tenant. Returns cases that now need a human review."""
        states = ("SCREENING", "HUMAN_SCREEN_REVIEW", "TIERING", "DUE_DILIGENCE", "ASSESSMENT", "VERIFICATION", "HUMAN_REVIEW", "CONTRACTING",
                  "FINAL_APPROVAL", "ONBOARDED", "MONITORING", "ON_HOLD")
        rows = self.store.query(f"SELECT case_id FROM cases WHERE tenant_id=? AND state IN ({','.join('?' * len(states))})", (tenant_id, *states))
        return [r["case_id"] for r in rows if self._rescreen_one(case_id=r["case_id"])]

    @case_locked
    def _rescreen_one(self, case_id: str) -> bool:
        case = self.case(case_id)
        if case["state"] == "SCREENING":
            return self.advance(case_id)["state"] == "HUMAN_SCREEN_REVIEW"
        try:
            needs = self._rescreen(case)
        except ScreeningBlocked as e:
            self._block_screening(case, e.reasons)
            return False
        if case["state"] == "HUMAN_SCREEN_REVIEW":
            self.advance(case_id)
        return needs

    def sweep(self, tenant_id: str) -> dict:
        """Scheduled job: staleness (A11), conditional approval expiry, SLA breaches."""
        stale = steward.sweep(self.svc, tenant_id)
        expired = []
        for c in self.store.query("SELECT * FROM cases WHERE tenant_id=? AND conditional_expires IS NOT NULL AND state NOT IN ('MONITORING','REJECTED','CLOSED')", (tenant_id,)):
            if (parse_date(c["conditional_expires"]) or now().date()) < now().date():
                self.store.update("vendor", "vendor_id", c["vendor_id"], {"status": "SUSPENDED", "updated_at": iso(now())})
                self.store.audit(tenant_id, "system:workflow", "system", "CONDITIONAL_EXPIRED", "case", c["case_id"], {})
                expired.append(c["case_id"])
        overdue = [t["task_id"] for t in self.store.query("SELECT * FROM gate_tasks WHERE tenant_id=? AND status='OPEN'", (tenant_id,))
                   if (parse_date(t["due_at"][:10]) or now().date()) < now().date()]
        return {"stale": len(stale), "conditional_expired": expired, "sla_overdue": overdue, "documents_purged": self.purge_expired(tenant_id)}
