"""HTTP API (Starlette ASGI). Thin layer: authN/authZ, validation, idempotency, error mapping. All rules live in Workflow/PolicyEngine.

Dev auth: `Authorization: Bearer dev.<user>.<role>[.<tenant>]` (VRO_DEV_AUTH=1). Production must put OIDC in front (plan §8.4).
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import Counter
from pathlib import Path

import anyio
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import packet as packet_mod
from .agents.services import Services
from .config import ROOT, Settings, is_production
from .llm_gateway import BudgetExceeded, GatewayError, KillSwitchActive
from .llm_release import ReleaseError, descriptor, release_id
from .governance import SIGNOFF_CAPACITIES, GovernanceError, load_snapshot, provenance_problems, version_of
from .handlers import build_handlers
from .jobs import QueueFull, Worker
from .models import GateDecision
from .obs import Histogram, init_tracing, log, setup_logging, span
from .store import make_store
from .security import AuthError, OidcVerifier, RateLimiter, make_limiter, production_problems
from .policy import PolicyError
from .relist import apply_list_change
from .sanctions import ListRejected, ScreeningBlocked
from .util import iso, new_id, now, parse_date
from .workflow import Actor, NotFound, Workflow

METRICS: Counter = Counter()
MAX_BODY = 40_000_000


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


def jerr(status: int, code: str, message: str, trace: str = "", headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "trace_id": trace}}, status_code=status, headers=headers)


class ListUpdate(BaseModel):
    """Body of the sanctions-list-updated webhook."""
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(pattern=r"^[a-z0-9_]{1,64}$")
    dataset_version: str = Field(min_length=1, max_length=200)
    published_at: str | None = None                            # used when the file itself states no publication date
    effective_at: str | None = None
    checksum: str = Field(pattern=r"^[0-9a-fA-F]{64}$")        # sha256 of the decoded content
    content_base64: str


VIEW = ("read", "read_own")                    # read_own is further limited to the caller's own cases
ANY_GATE = ("<any gate role>",)
SIGNERS = ("policy_signoff_compliance", "policy_signoff_legal", "policy_signoff_risk_owner")
# (method, path, handler, permissions: the caller's role needs any one). Every authenticated route MUST be listed here.
AUTHZ: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("POST", "/v1/cases", "cases_create", ("create_case",)),
    ("GET", "/v1/cases", "cases_list", VIEW),
    ("GET", "/v1/cases/{cid}", "case_get", VIEW),
    ("POST", "/v1/cases/{cid}/documents", "doc_upload", ("upload",)),
    ("GET", "/v1/cases/{cid}/documents/{did}", "doc_get", VIEW),
    ("GET", "/v1/cases/{cid}/documents/{did}/original", "doc_original", ("document_download",)),
    ("POST", "/v1/cases/{cid}/documents/{did}/review", "doc_review", ("document_review",)),
    ("GET", "/v1/cases/{cid}/documents/{did}/pages/{page}/image", "doc_page_image", VIEW),
    ("POST", "/v1/cases/{cid}/documents/{did}/delete", "doc_delete", ("document_delete",)),
    ("POST", "/v1/cases/{cid}/evidence-waivers", "evidence_waive", ("evidence_waive",)),
    ("GET", "/v1/cases/{cid}/claims", "claims_list", VIEW),
    ("POST", "/v1/cases/{cid}/gates/{gate}", "gate_decide", ANY_GATE),
    ("POST", "/v1/cases/{cid}/screening/{sid}", "screening_decide", ("gate:G1",)),
    ("POST", "/v1/cases/{cid}/findings/{fid}/disposition", "finding_disposition", ("finding_disposition",)),
    ("POST", "/v1/cases/{cid}/findings/{fid}/dispute", "finding_dispute", ("finding_dispute",)),
    ("POST", "/v1/cases/{cid}/questions/{qid}/answer", "question_answer", ("answer_question", "answer_sponsor_question", "answer_addressed")),
    ("POST", "/v1/cases/{cid}/actions/{action}", "simple_action", ("case_advance", "case_hold", "material_change", "contracting")),
    ("GET", "/v1/cases/{cid}/packet", "packet_get", VIEW),
    ("GET", "/v1/cases/{cid}/audit", "audit_case", VIEW),
    ("GET", "/v1/audit/export", "audit_export", ("audit_export",)),
    ("GET", "/v1/vendors/{vid}/timeline", "vendor_timeline", ("read",)),
    ("GET", "/v1/kpis", "kpis", ("read",)),
    ("GET", "/v1/admin/sanctions", "admin_sanctions", ("admin",)),
    ("POST", "/v1/admin/sanctions/{vid}/{action}", "admin_sanctions_decide", ("admin",)),
    ("GET", "/v1/admin/status", "admin_status", ("admin",)),
    ("POST", "/v1/admin/kill-switch", "admin_kill", ("kill_switch",)),
    ("GET", "/v1/admin/policy", "policy_status", ("policy_activate",) + SIGNERS),
    ("POST", "/v1/admin/policy/requests", "policy_request", ("policy_activate",)),
    ("POST", "/v1/admin/policy/requests/{aid}/signoffs", "policy_signoff", SIGNERS),
    ("POST", "/v1/admin/policy/requests/{aid}/eval", "policy_eval", ("policy_activate",)),
    ("POST", "/v1/admin/policy/requests/{aid}/approve", "policy_approve", ("policy_activate",)),
    ("POST", "/v1/admin/sweep", "sweep", ("admin",)),
    ("POST", "/v1/admin/audit/verify", "audit_verify", ("admin",)),
    ("GET", "/v1/jobs/{jid}", "job_get", VIEW),
    ("GET", "/v1/admin/llm", "llm_status", ("admin", "model_review")),
    ("POST", "/v1/admin/llm/reports", "llm_submit", ("admin",)),
    ("POST", "/v1/admin/llm/reports/{rid}/review", "llm_review", ("model_review",)),
    ("GET", "/v1/admin/jobs", "admin_jobs", ("admin",)),
    ("POST", "/v1/admin/jobs/{jid}/retry", "admin_job_retry", ("admin",)),
    ("GET", "/v1/dev/scenarios", "dev_scenarios", ("read", "create_case")),
    ("POST", "/v1/dev/scenarios/{key}/load", "dev_load", ("create_case",)),
)


LATENCY = Histogram()
_ID_SEG = re.compile(r"/[a-z]{1,5}_[0-9a-f]{8,}")
RATE_LIMITED: Counter = Counter()


class Ctx:
    """Per-app singletons so tests can build isolated apps."""
    def __init__(self, svc: Services):
        self.svc, self.wf = svc, Workflow(svc)


def client_ip(request: Request, trusted_hops: int) -> str:
    if trusted_hops > 0:
        xff = [x.strip() for x in request.headers.get("x-forwarded-for", "").split(",") if x.strip()]
        if len(xff) >= trusted_hops:
            return xff[-trusted_hops]                    # the address the outermost TRUSTED proxy saw; anything left of it is client-controlled
    return request.client.host if request.client else "unknown"


class Auth:
    """Resolves the caller (dev token or OIDC JWT), applies per-principal rate limits and scopes the DB session to the caller's tenant."""
    def __init__(self, svc: Services):
        self.svc, s = svc, svc.settings
        self.oidc = OidcVerifier.from_settings(s)
        self.limiter = make_limiter(s)
        self.fail_limiter = RateLimiter()

    @staticmethod
    def _limit_class(request: Request) -> str:
        if request.method in ("GET", "HEAD"):
            return "read"
        return "upload" if request.url.path.endswith("/documents") or "/webhooks/" in request.url.path else "write"

    def _unauth(self, request: Request, reason: str, status: int = 401):
        METRICS[("auth", "failed")] += 1
        ok, retry = self.fail_limiter.hit("ip:" + client_ip(request, self.svc.settings.trusted_proxies), self.svc.settings.rate_limit_auth_fail_rpm)
        if not ok:
            RATE_LIMITED["auth_fail"] += 1
            raise ApiError(429, "E_RATE", "too many failed authentication attempts", {"Retry-After": str(int(retry) + 1)})
        log("auth_failed", logging.WARNING, reason=reason, path=request.url.path)          # reason is for operators; the client sees a generic message
        raise ApiError(status, "E_AUTH", "missing or invalid credentials" if status == 401 else "access denied")

    def actor(self, request: Request) -> Actor:
        if cached := getattr(request.state, "actor", None):      # authenticate and rate limit once per request
            return cached
        self.svc.refresh_policy()
        s, svc = self.svc.settings, self.svc
        h = request.headers.get("authorization", "")
        if not h.lower().startswith("bearer "):
            self._unauth(request, "no bearer token")
        tok = h[7:].strip()
        if s.dev_auth and tok.startswith("dev."):
            parts = tok[4:].split(".")
            if len(parts) < 2 or not parts[0] or parts[1] not in svc.policy.gates["roles"]:
                self._unauth(request, "bad dev token")
            actor = Actor(parts[0], parts[1], parts[2] if len(parts) > 2 else "t_demo")
        elif self.oidc:
            try:
                pr = self.oidc.verify(tok)
            except AuthError as e:
                self._unauth(request, e.reason, e.status)
            known = [r for r in pr.roles if r in svc.policy.gates["roles"]]
            want = request.headers.get("x-vro-role")
            if want:
                if want not in known:
                    self._unauth(request, f"role {want!r} not granted to {pr.user_id}", 403)
                role = want
            elif len(known) == 1:
                role = known[0]
            elif not known:
                self._unauth(request, "no recognised role", 403)
            else:
                raise ApiError(400, "E_ROLE_AMBIGUOUS", "you hold several roles; choose one with the X-VRO-Role header")
            actor = Actor(pr.user_id, role, pr.tenant_id)
        else:
            self._unauth(request, "no authenticator accepts this token")
        cls = self._limit_class(request)
        limit = {"read": s.rate_limit_rpm, "write": s.rate_limit_write_rpm, "upload": s.rate_limit_upload_rpm}[cls]
        ok, retry = self.limiter.hit(f"{actor.tenant_id}:{actor.user_id}:{cls}", limit)
        if not ok:
            RATE_LIMITED[cls] += 1
            raise ApiError(429, "E_RATE", "rate limit exceeded", {"Retry-After": str(int(retry) + 1)})
        svc.store.set_tenant(actor.tenant_id)             # row-level security scope for this request (no-op on SQLite)
        request.state.actor = actor
        return actor


def actor_of(request: Request, svc: Services) -> Actor:
    return svc.auth.actor(request)


def need(actor: Actor, svc: Services, perm: str) -> None:
    if not svc.policy.role_can(actor.role, perm):
        raise ApiError(403, "E_ROLE", f"role '{actor.role}' lacks permission '{perm}'")


def need_platform(actor: Actor, svc: Services) -> None:
    """Kill switches, policy activation and sanctions lists affect every tenant: only administrators of the operator's tenant may use them."""
    if actor.tenant_id != svc.settings.platform_tenant:
        raise ApiError(403, "E_PLATFORM", "this action affects all tenants and is reserved for platform administrators")


def raw_body(request: Request) -> bytes:
    return getattr(request.state, "raw", b"")


def body_json(request: Request) -> dict:
    raw = raw_body(request)
    if len(raw) > MAX_BODY:
        raise ApiError(413, "E_SIZE", "request body too large")
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        raise ApiError(400, "E_JSON", "invalid JSON body")
    if not isinstance(d, dict):
        raise ApiError(400, "E_JSON", "JSON object expected")
    return d


def offload(fn):
    """Run a blocking handler in a worker thread so database and model calls never stall the event loop (health checks, other users)."""
    async def endpoint(request: Request):
        if request.method in ("POST", "PUT", "PATCH"):
            chunks, size = [], 0
            async for chunk in request.stream():                   # enforce the limit while receiving: Content-Length may be absent
                size += len(chunk)
                if size > MAX_BODY:
                    return jerr(413, "E_SIZE", "request body too large", getattr(request.state, "trace", ""))
                chunks.append(chunk)
            request.state.raw = b"".join(chunks)
        return await anyio.to_thread.run_sync(fn, request)
    endpoint.__name__ = getattr(fn, "__name__", "endpoint")
    return endpoint


def build_app(svc: Services | None = None) -> Starlette:
    svc = svc or Services()
    C = Ctx(svc)
    st, wf = svc.store, C.wf
    svc.auth = Auth(svc)
    jobs = svc.jobs
    embedded = (Worker(jobs, build_handlers(svc, wf), concurrency=svc.settings.job_embedded_workers,
                       limits={"document": svc.settings.job_document_concurrency}) if svc.settings.job_embedded_workers else None)
    if embedded:
        embedded.start()

    isolation_cache: list = [float("-inf"), []]
    prod = is_production(svc.settings.app_env)

    def idem(request: Request, actor: Actor):
        k = request.headers.get("idempotency-key")
        if not k:
            return None, None
        key = f"{actor.tenant_id}:{actor.user_id}:{actor.role}:{request.method}:{request.url.path}:{k}"
        row = st.get("idempotency", "key", key)
        return key, (row["response"] if row else None)

    def remember(key, resp: dict, actor: Actor):
        if key:
            st.insert("idempotency", {"key": key, "tenant_id": actor.tenant_id, "response": resp, "created_at": iso(now())})

    def case_view(case_id: str, actor: Actor) -> dict:
        c = wf.visible(case_id, actor)
        q = st.query
        tasks = q("SELECT * FROM gate_tasks WHERE case_id=? ORDER BY created_at", (case_id,))
        a = st.one("SELECT * FROM assessments WHERE case_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (case_id,))
        timeline = q("SELECT seq, ts, actor, actor_type, action, payload FROM audit_events WHERE entity_id=? OR (entity_type='document' AND payload LIKE ?) ORDER BY seq",
                     (case_id, f'%{c["vendor_id"]}%'))
        docs = q("SELECT doc_id, doc_type, filename, sha256, quarantine_status, status_reason, hidden_text_flag, injection_flags, page_count, uploaded_by, uploaded_at, supersedes_doc_id, processed "
                 "FROM documents WHERE vendor_id=? AND tenant_id=? ORDER BY uploaded_at", (c["vendor_id"], actor.tenant_id))
        plan = svc.case_plan(case_id)
        return {
            "case": {k: c[k] for k in ("case_id", "tenant_id", "vendor_id", "requester_id", "preparer_id", "state", "proposed_tier", "final_tier", "emergency",
                                       "hold_reason", "conditional_expires", "created_at", "updated_at", "jurisdictions", "intake", "context")},
            "tasks": tasks, "assessment": a, "documents": docs,
            "missing_docs": wf.missing_docs(c) if c["state"] not in ("NEW",) else [],
            "evidence_blockers": wf.evidence_blockers(c) if c["state"] not in ("NEW", "INTAKE_REVIEW", "REJECTED", "CLOSED") else [],
            "llm_degraded": wf.llm_degradations(case_id),
            "plan": plan, "screening": q("SELECT * FROM screening_results WHERE case_id=? AND superseded_at IS NULL ORDER BY score DESC", (case_id,)),
            "screening_history": q("SELECT * FROM screening_results WHERE case_id=? AND superseded_at IS NOT NULL ORDER BY superseded_at DESC", (case_id,)),
            "findings": q("SELECT * FROM findings WHERE case_id=? AND status='OPEN' ORDER BY CASE severity WHEN 'CRITICAL' THEN 0 WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 WHEN 'LOW' THEN 3 ELSE 4 END", (case_id,)),
            "questions": q("SELECT * FROM questions WHERE case_id=? ORDER BY created_at", (case_id,)),
            "drafts": q("SELECT * FROM drafts WHERE case_id=? ORDER BY created_at", (case_id,)),
            "approvals": q("SELECT * FROM approvals WHERE case_id=? ORDER BY decided_at", (case_id,)),
            "claim_counts": {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM claims WHERE vendor_id=? AND tenant_id=? GROUP BY status",
                                                                 (c["vendor_id"], actor.tenant_id))},
            "open_critical": wf.open_criticals(case_id), "timeline": timeline,
            "allowed_gate_roles": {g: svc.policy.gate_roles(g, c["final_tier"] or c["proposed_tier"]) for g in ("G0", "G1", "G2", "G3", "G4", "GX")},
        }

    # ---------------------------------------------------------------- handlers
    async def healthz(request):
        return JSONResponse({"status": "ok"})

    def readyz(request):
        """Readiness = can this replica do useful work? Cheap checks only; the O(n) audit-chain scan runs in /v1/admin/audit/verify and the sweep."""
        try:
            st.one("SELECT 1 x")
        except Exception as e:  # noqa: BLE001
            log("not_ready", logging.ERROR, error=type(e).__name__)
            return jerr(503, "E_NOT_READY", "database unavailable")
        if prod:
            at, problems = isolation_cache
            if time.monotonic() - at > 30:                     # catalog queries: cheap, but not on every probe
                try:
                    problems = st.preflight(svc.settings.pg_app_role)
                except Exception as e:  # noqa: BLE001
                    problems = [f"preflight failed: {type(e).__name__}"]
                isolation_cache[:] = [time.monotonic(), problems]
            if problems:
                log("not_ready", logging.CRITICAL, isolation_problems=problems)
                return jerr(503, "E_NOT_READY", "database tenant isolation is not verified")
        verified = st.get("flags", "name", "audit_chain_ok")
        open_breakers = [getattr(p, "name", str(i)) for i, (p, b) in enumerate(zip(svc.gateway.providers, svc.gateway.breakers)) if b.state == "open"]
        screening_ok = svc.sanctions.health()["ok"]
        return JSONResponse({"status": "ready", "screening_blocked": not screening_ok, "policy_version": svc.policy.version, "llm_provider": svc.settings.llm_provider,
                             "kill_switch": st.flag("kill_switch") == "1", "llm_circuit_open": open_breakers,
                             "audit_chain_ok": None if not verified else verified["value"] == "1", "audit_verified_at": verified and verified["updated_at"]})

    def metrics(request):
        """Prometheus text format. Expose only on the cluster network (NetworkPolicy / ingress rule), never publicly."""
        L = ["# TYPE vro_http_requests_total counter"]
        for k, n in sorted(METRICS.items(), key=lambda kv: str(kv[0])):
            if len(k) == 2 and isinstance(k[1], int):
                L.append(f'vro_http_requests_total{{method="{k[0]}",status="{k[1]}"}} {n}')
        L += ["# TYPE vro_rate_limited_total counter"] + [f'vro_rate_limited_total{{class="{c}"}} {n}' for c, n in sorted(RATE_LIMITED.items())]
        L += [f'vro_auth_failures_total {METRICS[("auth", "failed")]}', f'vro_webhook_bad_signature_total {METRICS[("webhook", "bad_sig")]}']
        L += LATENCY.render("vro_http_request_seconds", ("method", "route"))
        L.append("# TYPE vro_cases gauge")
        for r in st.query("SELECT state, COUNT(*) n FROM cases GROUP BY state"):
            L.append(f'vro_cases{{state="{r["state"]}"}} {r["n"]}')
        L.append("# TYPE vro_claims gauge")
        for r in st.query("SELECT status, COUNT(*) n FROM claims GROUP BY status"):
            L.append(f'vro_claims{{status="{r["status"]}"}} {r["n"]}')
        stats = jobs.stats()
        L.append("# TYPE vro_jobs gauge")
        for status in ("QUEUED", "RUNNING", "DONE", "FAILED", "DEAD"):          # queue depth, running, failures and dead letters
            L.append(f'vro_jobs{{status="{status}"}} {sum(t["counts"].get(status, 0) for t in stats.values())}')
        L.append("# TYPE vro_jobs_tenant gauge")
        for tenant, t in sorted(stats.items()):
            label = re.sub(r"[^A-Za-z0-9_.-]", "_", tenant)
            L += [f'vro_jobs_tenant{{tenant="{label}",status="{s}"}} {n}' for s, n in sorted(t["counts"].items())]
            L.append(f'vro_job_retries_total{{tenant="{label}"}} {t["retries"]}')
        L.append(f'vro_job_oldest_queued_age_seconds {max([t["oldest_queued_age_s"] for t in stats.values()], default=0.0)}')
        runs, cost, calls = 0, 0.0, Counter()
        for tenant in [*st.tenant_ids(), "_platform"]:                 # persistent, cross-replica figures (per tenant because of RLS)
            with st.tenant_scope(tenant):
                r = st.one("SELECT COUNT(*) n FROM agent_runs WHERE tenant_id=?", (tenant,))
                runs += r["n"]
                for x in st.query("SELECT provider, status, COUNT(*) n, COALESCE(SUM(cost_usd),0) c FROM llm_calls WHERE tenant_id=? GROUP BY provider, status", (tenant,)):
                    calls[(x["provider"], x["status"])] += x["n"]
                    cost += x["c"]
        L.append("# TYPE vro_llm_requests counter")
        for (provider, status), n in sorted(calls.items()):
            L.append(f'vro_llm_requests{{provider="{re.sub(r"[^A-Za-z0-9_.,-]", "_", str(provider))}",status="{status}"}} {n}')
        L.append(f"vro_llm_release_approved {int(not svc.gateway.release_problems())}")
        g = svc.gateway
        L += [f"vro_agent_cost_usd_total {cost}", f"vro_agent_runs_total {runs}", f"vro_llm_calls_total {g.stats['calls']}", f"vro_llm_retries_total {g.stats['retries']}",
              f"vro_llm_fallbacks_total {g.stats['fallbacks']}", f"vro_llm_tokens_in_total {g.stats['tokens_in']}", f"vro_llm_tokens_out_total {g.stats['tokens_out']}",
              f"vro_llm_latency_seconds_total {g.stats['latency_s']}"]
        for i, b in enumerate(g.breakers):
            L.append(f'vro_llm_circuit_open{{provider="{getattr(g.providers[i], "name", i)}"}} {1 if b.state == "open" else 0}')
        L.append(f"vro_screening_blocked {int(not svc.sanctions.health()['ok'])}")
        v = st.get("flags", "name", "audit_chain_ok")
        L.append(f"vro_audit_chain_ok {-1 if not v else int(v['value'] == '1')}")
        return PlainTextResponse("\n".join(L) + "\n")

    def cases_create(request):
        actor = actor_of(request, svc)
        key, prior = idem(request, actor)
        if prior:
            return JSONResponse(prior, status_code=200, headers={"Idempotent-Replay": "true"})
        c = wf.create_case(actor, body_json(request))
        out = {"case_id": c["case_id"], "state": c["state"]}
        remember(key, out, actor)
        return JSONResponse(out, status_code=201)

    def cases_list(request):
        actor = actor_of(request, svc)
        state = request.query_params.get("state")
        sql, p = ("SELECT c.case_id, c.state, c.proposed_tier, c.final_tier, c.requester_id, c.created_at, c.updated_at, c.emergency, v.legal_name, "
                  "(SELECT MIN(due_at) FROM gate_tasks g WHERE g.case_id=c.case_id AND g.status='OPEN') next_due, "
                  "(SELECT GROUP_CONCAT(gate) FROM gate_tasks g WHERE g.case_id=c.case_id AND g.status='OPEN') open_gates "
                  "FROM cases c LEFT JOIN vendor v ON v.vendor_id=c.vendor_id WHERE c.tenant_id=?"), [actor.tenant_id]
        if state:
            sql += " AND c.state=?"; p.append(state)
        if not svc.policy.role_can(actor.role, "read"):
            sql += " AND c.requester_id=?"; p.append(actor.user_id)
        return JSONResponse({"cases": st.query(sql + " ORDER BY c.updated_at DESC LIMIT 500", p)})

    def case_get(request):
        actor = actor_of(request, svc)
        return JSONResponse(case_view(request.path_params["cid"], actor))

    def doc_upload(request):
        actor = actor_of(request, svc)
        cid = request.path_params["cid"]
        ct = request.headers.get("content-type", "")
        if ct.startswith("application/json"):
            d = body_json(request)
            try:
                data = base64.b64decode(d["content_base64"], validate=True)
            except Exception:  # noqa: BLE001
                raise ApiError(400, "E_B64", "content_base64 must be valid base64")
            name, dtype = d.get("filename") or "upload.bin", d.get("doc_type")
        else:
            data = raw_body(request)
            name, dtype = request.headers.get("x-filename", "upload.bin"), request.headers.get("x-doc-type")
        r = wf.upload_document(actor, cid, name, data, dtype)          # the name is validated, never used as a path
        code = {None: 422, "PENDING": 202, "FAILED": 503}.get(r["status"] if r.get("doc_id") else None, 201)
        return JSONResponse(r, status_code=code)

    def doc_get(request):
        actor = actor_of(request, svc)
        c = wf.visible(request.path_params["cid"], actor)
        d = st.one("SELECT * FROM documents WHERE doc_id=? AND vendor_id=? AND tenant_id=?", (request.path_params["did"], c["vendor_id"], actor.tenant_id))
        if not d:
            raise NotFound(request.path_params["did"])
        claims = []
        for e in st.query("SELECT e.page, e.quote, e.claim_id, c.statement, c.status FROM claim_evidence e JOIN claims c ON c.claim_id=e.claim_id WHERE e.doc_id=?", (d["doc_id"],)):
            claims.append(e)
        return JSONResponse({"doc": {k: d[k] for k in ("doc_id", "doc_type", "filename", "sha256", "size", "quarantine_status", "status_reason", "hidden_text_flag",
                                                       "injection_flags", "page_count", "uploaded_by", "uploaded_at", "processed_at")},
                             "pages": (d["clean_text"] or "").split("\f") if d["clean_text"] else [], "citations": claims,
                             "page_hashes": (d["parse_meta"] or {}).get("pages", []), "page_images": sorted((d["parse_meta"] or {}).get("page_images", {}), key=int)})

    def doc_original(request):
        actor = actor_of(request, svc)
        c = wf.visible(request.path_params["cid"], actor)
        d = st.one("SELECT * FROM documents WHERE doc_id=? AND vendor_id=? AND tenant_id=?", (request.path_params["did"], c["vendor_id"], actor.tenant_id))
        if not d or not d["storage_key"]:
            raise NotFound(request.path_params["did"])
        if d["quarantine_status"] in ("QUARANTINED", "PENDING"):
            raise ApiError(409, "E_QUARANTINE", "quarantined and unscanned files cannot be downloaded")
        data = svc.blobs.get(actor.tenant_id, d["storage_key"], d["sha256"])
        st.audit(actor.tenant_id, actor.user_id, "human", "DOCUMENT_DOWNLOADED", "document", d["doc_id"], {})
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", d["filename"])
        return Response(data, media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{safe}"'})

    def doc_review(request):
        actor = actor_of(request, svc)
        d = body_json(request)
        return JSONResponse(wf.review_document(actor, request.path_params["cid"], request.path_params["did"], str(d.get("decision", "")),
                                               str(d.get("rationale", ""))))

    def doc_page_image(request):
        actor = actor_of(request, svc)
        c = wf.visible(request.path_params["cid"], actor)
        d = st.one("SELECT * FROM documents WHERE doc_id=? AND vendor_id=? AND tenant_id=?", (request.path_params["did"], c["vendor_id"], actor.tenant_id))
        img = (((d or {}).get("parse_meta") or {}).get("page_images") or {}).get(request.path_params["page"])
        if not img:
            raise NotFound(request.path_params["page"])
        return Response(svc.blobs.get(actor.tenant_id, img["key"], img["sha256"]), media_type="image/png")

    def doc_delete(request):
        actor = actor_of(request, svc)
        return JSONResponse(wf.delete_document(actor, request.path_params["cid"], request.path_params["did"], str(body_json(request).get("rationale", ""))))

    def evidence_waive(request):
        actor = actor_of(request, svc)
        d = body_json(request)
        return JSONResponse(wf.waive_evidence(actor, request.path_params["cid"], str(d.get("rationale", "")), d.get("doc_type"), d.get("doc_id"),
                                              d.get("expires_at")), status_code=201)

    def claims_list(request):
        actor = actor_of(request, svc)
        c = wf.visible(request.path_params["cid"], actor)
        rows = svc.ledger.get_claims(c["tenant_id"], c["vendor_id"], None, request.query_params.get("predicate"), request.query_params.get("status"),
                                     include_stale=True, with_evidence=True)
        if not request.query_params.get("status"):
            rows += [dict(r, evidence=svc.ledger.evidence(r["claim_id"]), badge=r["status"]) for r in
                     st.query("SELECT * FROM claims WHERE vendor_id=? AND tenant_id=? AND status IN ('REFUTED','SUPERSEDED')", (c["vendor_id"], actor.tenant_id))]
        return JSONResponse({"claims": rows})

    def gate_decide(request):
        actor = actor_of(request, svc)
        d = GateDecision.model_validate(body_json(request))
        key, prior = idem(request, actor)
        if prior:
            return JSONResponse(prior, headers={"Idempotent-Replay": "true"})
        gate = request.path_params["gate"].upper()
        c = wf.request_emergency(actor, request.path_params["cid"], d) if gate == "GX" else wf.decide_gate(actor, request.path_params["cid"], gate, d)
        out = {"state": c["state"]}
        remember(key, out, actor)
        return JSONResponse(out)

    def screening_decide(request):
        actor = actor_of(request, svc)
        d = body_json(request)
        c = wf.decide_screening(actor, request.path_params["cid"], request.path_params["sid"], d.get("decision", ""), d.get("rationale", ""))
        return JSONResponse({"state": c["state"]})

    def finding_disposition(request):
        actor = actor_of(request, svc)
        d = body_json(request)
        return JSONResponse(wf.disposition_finding(actor, request.path_params["cid"], request.path_params["fid"], d.get("action", ""), d.get("rationale", ""), d.get("expires_at")))

    def finding_dispute(request):
        actor = actor_of(request, svc)
        d = body_json(request)
        if len((d.get("reason") or "").strip()) < 5:
            raise ApiError(422, "E_REASON", "a reason is required")
        return JSONResponse(wf.dispute_finding(actor, request.path_params["cid"], request.path_params["fid"], d["reason"]))

    def question_answer(request):
        actor = actor_of(request, svc)
        d = body_json(request)
        return JSONResponse(wf.answer_question(actor, request.path_params["cid"], request.path_params["qid"], d.get("answer", "")))

    def simple_action(request):
        actor = actor_of(request, svc)
        cid, act = request.path_params["cid"], request.path_params["action"]
        d = body_json(request)
        if act == "contracting-complete":
            c = wf.complete_contracting(actor, cid, d.get("note", "contract negotiated"))
        elif act == "proceed-with-gaps":
            c = wf.proceed_with_gaps(actor, cid)
        elif act == "hold":
            c = wf.hold(actor, cid, d.get("reason", "on hold"))
        elif act == "resume":
            c = wf.resume(actor, cid, d.get("to"))
        elif act == "material-change":
            c = wf.material_change(actor, cid, d.get("kind", "unspecified"))
        elif act == "advance":
            if request.query_params.get("async") == "1":      # slow model calls: return 202 and poll /v1/jobs/{id}
                wf.visible(cid, actor)
                need(actor, svc, "case_advance")
                key, prior = idem(request, actor)
                if prior:
                    return JSONResponse(prior, status_code=202, headers={"Idempotent-Replay": "true"})
                job = jobs.submit(actor.tenant_id, "advance", case_id=cid, requested_by=actor.user_id)
                remember(key, {"job_id": job["job_id"], "status": job["status"]}, actor)
                return JSONResponse({"job_id": job["job_id"], "status": job["status"]}, status_code=202, headers={"Location": f"/v1/jobs/{job['job_id']}"})
            c = wf.request_advance(actor, cid)
        else:
            raise ApiError(404, "E_NOT_FOUND", "unknown action")
        return JSONResponse({"state": c["state"]})

    def packet_get(request):
        actor = actor_of(request, svc)
        cid = request.path_params["cid"]
        wf.visible(cid, actor)
        p = packet_mod.build(svc, cid)
        if request.query_params.get("format") == "json":
            return JSONResponse(json.loads(json.dumps(p, default=str)))
        return HTMLResponse(packet_mod.render_html(p))

    def audit_case(request):
        actor = actor_of(request, svc)
        cid = request.path_params["cid"]
        wf.visible(cid, actor)
        return JSONResponse({"events": st.query("SELECT seq, ts, actor, actor_type, action, entity_type, entity_id, payload, hash FROM audit_events WHERE tenant_id=? AND entity_id=? ORDER BY seq", (actor.tenant_id, cid))})

    def audit_export(request):
        actor = actor_of(request, svc)
        need(actor, svc, "audit_export")
        rows = st.query("SELECT * FROM audit_events WHERE tenant_id=? ORDER BY seq", (actor.tenant_id,))
        st.audit(actor.tenant_id, actor.user_id, "human", "AUDIT_EXPORT", "tenant", actor.tenant_id, {"rows": len(rows)})
        return JSONResponse({"chain": st.verify_audit_chain(), "events": rows})

    def vendor_timeline(request):
        actor = actor_of(request, svc)
        v = st.one("SELECT * FROM vendor WHERE vendor_id=? AND tenant_id=?", (request.path_params["vid"], actor.tenant_id))
        if not v:
            raise NotFound(request.path_params["vid"])
        return JSONResponse({"vendor": v, "cases": st.query("SELECT case_id, state, final_tier, created_at FROM cases WHERE vendor_id=? AND tenant_id=?", (v["vendor_id"], actor.tenant_id)),
                             "claims": svc.ledger.get_claims(actor.tenant_id, v["vendor_id"], include_stale=True),
                             "stale_debt": svc.ledger.stale_debt(actor.tenant_id)})

    def kpis(request):
        actor = actor_of(request, svc)
        t = actor.tenant_id
        q = st.query
        by_state = {r["state"]: r["n"] for r in q("SELECT state, COUNT(*) n FROM cases WHERE tenant_id=? GROUP BY state", (t,))}
        sev = {r["severity"]: r["n"] for r in q("SELECT f.severity, COUNT(*) n FROM findings f WHERE f.tenant_id=? AND f.status='OPEN' GROUP BY f.severity", (t,))}
        cl = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM claims WHERE tenant_id=? GROUP BY status", (t,))}
        total = sum(cl.values()) or 1
        cost = st.one("SELECT COALESCE(SUM(cost_usd),0) c, COUNT(*) n FROM agent_runs WHERE tenant_id=?", (t,))
        overdue = [x for x in q("SELECT due_at, gate, case_id FROM gate_tasks WHERE tenant_id=? AND status='OPEN'", (t,)) if x["due_at"] and x["due_at"] < iso(now())]
        disputes = st.one("SELECT COUNT(*) n FROM feedback WHERE tenant_id=? AND kind='finding_dispute'", (t,))["n"]
        return JSONResponse({"cases_by_state": by_state, "open_findings_by_severity": sev, "claims_by_status": cl,
                             "trusted_ratio": round(cl.get("TRUSTED", 0) / total, 3), "stale_debt": svc.ledger.stale_debt(t),
                             "sla_overdue": overdue, "finding_disputes": disputes, "agent_cost_usd": cost["c"], "agent_runs": cost["n"]})

    # ---- admin
    def admin_status(request):
        actor = actor_of(request, svc)
        need(actor, svc, "admin")
        return JSONResponse({"kill_switch": st.flag("kill_switch") == "1", "agents_killed": [r["name"] for r in st.query("SELECT name FROM flags WHERE name LIKE 'kill:%' AND value='1'")],
                             "policy_version": svc.policy.version, "policy_pack": svc.policy.pack_name, "llm_provider": svc.settings.llm_provider,
                             "activations": st.query("SELECT * FROM policy_activations WHERE tenant_id=? ORDER BY created_at DESC LIMIT 20", (actor.tenant_id,)),
                             "audit_chain": st.verify_audit_chain()})

    def admin_kill(request):
        actor = actor_of(request, svc)
        need(actor, svc, "kill_switch")
        need_platform(actor, svc)
        d = body_json(request)
        name = f"kill:{d['agent']}" if d.get("agent") else "kill_switch"
        st.set_flag(name, "1" if d.get("on") else "0", actor.user_id)
        st.audit(actor.tenant_id, actor.user_id, "human", "KILL_SWITCH", "flag", name, {"on": bool(d.get("on"))})
        return JSONResponse({"flag": name, "on": bool(d.get("on"))})

    def _activation(request, actor):
        a = st.get("policy_activations", "activation_id", request.path_params["aid"])
        if not a or a["tenant_id"] != actor.tenant_id:
            raise NotFound(request.path_params["aid"])
        return a

    def policy_status(request):
        actor = actor_of(request, svc)
        need_platform(actor, svc)
        gov = svc.governance
        pending = st.query("SELECT * FROM policy_activations WHERE tenant_id=? ORDER BY created_at DESC LIMIT 20", (actor.tenant_id,))
        for r in pending:
            r["signoffs"] = gov.signoffs(r["version"]) if r["version"] else []
            snap = r["version"] and gov.snapshot(r["version"])
            r["provenance_problems"] = len(provenance_problems(snap, now().date())) if snap else None
        return JSONResponse({"governance": svc.settings.policy_governance, "loaded_version": svc.policy.version, "problems": svc.policy_problems()[:200],
                             "activations": gov.history(), "requests": pending})

    def policy_request(request):
        actor = actor_of(request, svc)
        need_platform(actor, svc)
        d = body_json(request)
        gov = svc.governance
        effective = d.get("effective_from")
        if effective and not parse_date(str(effective)):
            raise ApiError(422, "E_DATE", "effective_from must be an ISO date or timestamp")
        if d.get("version"):                                   # rollback: return to a version that was in force before
            version, kind = str(d["version"]), "rollback"
            snap = gov.snapshot(version)
            if not snap or not gov.was_activated(version):
                raise ApiError(404, "E_VERSION", "only a previously activated version can be rolled back to")
            pack = snap["pack"]
        else:
            pack, kind = str(d.get("pack", "")), "activate"
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", pack):
                raise ApiError(404, "E_PACK", "unknown policy pack")
            try:
                snap = load_snapshot(svc.settings.policy_dir, pack)
            except GovernanceError as e:
                raise ApiError(404, e.code, e.message)
            version = gov.record_version(snap, actor.user_id)
        aid = new_id("pa_")
        st.insert("policy_activations", {"activation_id": aid, "tenant_id": actor.tenant_id, "pack": pack, "status": "REQUESTED", "requested_by": actor.user_id,
                                         "eval_passed": int(kind == "rollback"), "created_at": iso(now()), "version": version, "kind": kind,
                                         "effective_from": str(effective) if effective else None})
        st.audit(actor.tenant_id, actor.user_id, "human", "POLICY_ACTIVATION_REQUESTED", "policy", aid, {"pack": pack, "version": version, "kind": kind})
        return JSONResponse({"activation_id": aid, "status": "REQUESTED", "version": version,
                             "provenance_problems": provenance_problems(snap, now().date())[:50]}, status_code=201)

    def policy_eval(request):
        actor = actor_of(request, svc)
        need_platform(actor, svc)
        a = _activation(request, actor)
        snap = svc.governance.snapshot(a["version"])
        if svc.settings.policy_governance == "enforced":
            if not svc.settings.policy_benchmark:
                raise ApiError(409, "E_BENCHMARK", "VRO_POLICY_BENCHMARK must name an independently reviewed benchmark")
            from evals.benchmark import run as run_benchmark
            rep = run_benchmark(svc.settings.policy_benchmark, snapshot=snap)
            passed, failures, evidence = rep["supports_signoff"], rep["failures"] or ([] if rep["supports_signoff"] else ["benchmark is not independently reviewed"]), rep["sha256"]
        else:
            from evals.runner import run_all   # imported lazily: evals are a dev/CI component
            rep = run_all(pack=a["pack"], quick=True)
            passed, failures, evidence = rep["passed"], rep.get("failures", []), None
        st.update("policy_activations", "activation_id", a["activation_id"], {"eval_passed": int(passed)})
        st.audit(actor.tenant_id, actor.user_id, "human", "POLICY_EVAL_RUN", "policy", a["activation_id"], {"passed": passed, "benchmark_sha256": evidence})
        return JSONResponse({"passed": passed, "failures": failures, "benchmark_sha256": evidence})

    def policy_signoff(request):
        actor = actor_of(request, svc)
        need_platform(actor, svc)
        d = body_json(request)
        capacity = str(d.get("capacity", ""))
        if capacity not in SIGNOFF_CAPACITIES:
            raise ApiError(422, "E_CAPACITY", f"capacity must be one of {', '.join(SIGNOFF_CAPACITIES)}")
        need(actor, svc, f"policy_signoff_{capacity}")
        a = st.get("policy_activations", "activation_id", request.path_params["aid"])
        if not a or a["tenant_id"] != actor.tenant_id:
            raise NotFound(request.path_params["aid"])
        if a["requested_by"] == actor.user_id:
            raise PolicyError("E_4EYES", "the requester cannot sign off their own request")
        try:
            sid = svc.governance.sign(a["version"], capacity, actor.user_id, actor.tenant_id, str(d.get("rationale", "")), d.get("benchmark_sha256"))
        except GovernanceError as e:
            raise ApiError(409, e.code, e.message)
        st.audit(actor.tenant_id, actor.user_id, "human", "POLICY_SIGNOFF", "policy", a["activation_id"], {"capacity": capacity, "version": a["version"]})
        return JSONResponse({"signoff_id": sid, "outstanding": svc.governance.signoff_problems(a["version"])}, status_code=201)

    def policy_approve(request):
        actor = actor_of(request, svc)
        need_platform(actor, svc)
        a = _activation(request, actor)
        if a["status"] != "REQUESTED":
            raise PolicyError("E_STATE", "this request has already been decided")
        if a["requested_by"] == actor.user_id:
            raise PolicyError("E_4EYES", "policy activation needs a second administrator")
        if not a["eval_passed"]:
            raise PolicyError("E_EVAL_GATE", "policy pack has not passed the evaluation gate (R9)")
        snap = svc.governance.snapshot(a["version"])
        if a["kind"] != "rollback" and version_of(load_snapshot(svc.settings.policy_dir, a["pack"])) != a["version"]:
            raise PolicyError("E_POLICY_DRIFT", "the pack files changed after the request was made; request activation again")
        if svc.settings.policy_governance == "enforced":
            problems = provenance_problems(snap, now().date())
            if problems:
                raise PolicyError("E_PROVENANCE", f"{len(problems)} policy items lack reviewed, in-date provenance, e.g. " + "; ".join(problems[:3]))
            missing = svc.governance.signoff_problems(a["version"], excluded_users=(a["requested_by"], actor.user_id))
            if missing:
                raise PolicyError("E_SIGNOFF", "; ".join(missing))
        requested = parse_date(a["effective_from"]) if a["effective_from"] else None
        effective = a["effective_from"] if requested and requested > now().date() else iso(now())
        svc.governance.activate(a["version"], effective, actor.user_id, a["activation_id"], a["kind"] or "activate")
        status = "SCHEDULED" if effective > iso(now()) else "ACTIVE"
        st.update("policy_activations", "activation_id", a["activation_id"], {"status": status, "approved_by": actor.user_id, "decided_at": iso(now())})
        st.audit(actor.tenant_id, actor.user_id, "human", "POLICY_ACTIVATED", "policy", a["activation_id"],
                 {"pack": a["pack"], "version": a["version"], "effective_from": effective, "kind": a["kind"]})
        svc.refresh_policy()
        return JSONResponse({"status": status, "policy_version": svc.policy.version, "effective_from": effective})

    def llm_status(request):
        actor = actor_of(request, svc)
        need_platform(actor, svc)
        current = descriptor(svc.settings)
        return JSONResponse({"governance": svc.settings.llm_governance, "release_id": release_id(current), "release": current,
                             "approved": svc.gateway.releases.approved(release_id(current)), "problems": svc.gateway.release_problems(),
                             "reports": svc.gateway.releases.listing()})

    def llm_submit(request):
        actor = actor_of(request, svc)
        need_platform(actor, svc)
        try:
            rid = svc.gateway.releases.submit(body_json(request).get("report") or {}, descriptor(svc.settings), actor.user_id)
        except ReleaseError as e:
            raise ApiError(409, e.code, e.message)
        st.audit(actor.tenant_id, actor.user_id, "human", "LLM_REPORT_SUBMITTED", "llm_release", rid, {})
        return JSONResponse({"report_id": rid}, status_code=201)

    def llm_review(request):
        actor = actor_of(request, svc)
        need_platform(actor, svc)
        d = body_json(request)
        try:
            row = svc.gateway.releases.review(request.path_params["rid"], actor.user_id, str(d.get("decision", "")), str(d.get("rationale", "")))
        except ReleaseError as e:
            raise ApiError(404 if e.code == "E_NOT_FOUND" else 409, e.code, e.message)
        st.audit(actor.tenant_id, actor.user_id, "human", f"LLM_RELEASE_{row['decision']}", "llm_release", row["release_id"], {"report_id": row["report_id"]})
        return JSONResponse({"release_id": row["release_id"], "decision": row["decision"]}, status_code=201)

    def admin_jobs(request):
        actor = actor_of(request, svc)
        status = request.query_params.get("status", "DEAD")
        rows = st.query("SELECT * FROM jobs WHERE tenant_id=? AND status=? ORDER BY created_at DESC LIMIT 200", (actor.tenant_id, status))
        return JSONResponse({"jobs": rows})

    def admin_job_retry(request):
        actor = actor_of(request, svc)
        j = jobs.retry(actor.tenant_id, request.path_params["jid"], actor.user_id)
        if not j:
            raise ApiError(409, "E_JOB", "no dead or failed job with that id can be re-queued")
        return JSONResponse({"job_id": j["job_id"], "status": j["status"]})

    def admin_sanctions(request):
        actor = actor_of(request, svc)
        need(actor, svc, "admin")
        return JSONResponse({**svc.sanctions.health(), "history": {sid: svc.sanctions.versions(sid) for sid in sorted(svc.sanctions.sources)}})

    def admin_sanctions_decide(request):
        actor = actor_of(request, svc)
        need(actor, svc, "admin")
        need_platform(actor, svc)
        vid, action = request.path_params["vid"], request.path_params["action"]
        if action not in ("activate", "resolve"):
            raise ApiError(404, "E_NOT_FOUND", "unknown action")
        rationale = str(body_json(request).get("rationale", ""))
        fn = svc.sanctions.activate if action == "activate" else svc.sanctions.resolve_failure
        try:
            row = fn(vid, by=actor.user_id, rationale=rationale)
        except ListRejected as e:
            raise ApiError(409, "E_LIST", str(e))
        fan = apply_list_change(svc, actor.user_id)
        st.set_tenant(actor.tenant_id)
        return JSONResponse({"version_id": row["version_id"], "status": row["status"], **fan})

    def sweep(request):
        actor = actor_of(request, svc)
        need(actor, svc, "admin")
        if svc.settings.job_mode == "queue":
            job = jobs.submit(actor.tenant_id, "sweep", requested_by=actor.user_id, limit=False)
            out = {"job_id": job["job_id"], "status": job["status"]}
        else:
            out = wf.sweep(actor.tenant_id)
        out["audit_chain_ok"] = _verify_audit(actor.user_id)["ok"]
        return JSONResponse(out)

    def _verify_audit(by: str) -> dict:
        r = st.verify_audit_chain()
        st.set_flag("audit_chain_ok", "1" if r["ok"] else "0", by)
        if not r["ok"]:
            log("AUDIT_CHAIN_BROKEN", logging.CRITICAL, first_bad_seq=r["first_bad_seq"])
        return r

    def audit_verify(request):
        actor = actor_of(request, svc)
        need(actor, svc, "admin")
        return JSONResponse(_verify_audit(actor.user_id))

    def job_get(request):
        actor = actor_of(request, svc)
        j = st.one("SELECT * FROM jobs WHERE job_id=? AND tenant_id=?", (request.path_params["jid"], actor.tenant_id))
        if not j:
            raise NotFound(request.path_params["jid"])
        if j["case_id"]:
            wf.visible(j["case_id"], actor)
        else:
            need(actor, svc, "read")
        return JSONResponse(j)

    # ---- dev/demo helpers (only when dev auth is on): load a SYNTHETIC scenario as a new case
    def dev_scenarios(request):
        actor_of(request, svc)
        if not svc.settings.dev_auth:
            raise ApiError(404, "E_NOT_FOUND", "not found")
        base = ROOT / "data" / "synth" / "vendors"
        out = []
        for d in sorted(base.glob("*/intake.json")) if base.exists() else []:
            exp = json.loads((d.parent / "expected.json").read_text())
            out.append({"key": d.parent.name, "name": json.loads(d.read_text())["legal_name"], "note": exp.get("note", ""), "docs": len(list((d.parent / "docs").glob("*")))})
        return JSONResponse({"scenarios": out})

    def dev_load(request):
        actor = actor_of(request, svc)
        if not svc.settings.dev_auth:
            raise ApiError(404, "E_NOT_FOUND", "not found")
        key = request.path_params["key"]
        d = ROOT / "data" / "synth" / "vendors" / Path(key).name
        if not (d / "intake.json").exists():
            raise ApiError(404, "E_NOT_FOUND", "unknown scenario")
        c = wf.create_case(actor, json.loads((d / "intake.json").read_text()))
        loader = Actor("demo-loader", "analyst", actor.tenant_id)
        for f in sorted((d / "docs").glob("*")):
            wf.upload_document(loader, c["case_id"], f.name, f.read_bytes())
        return JSONResponse({"case_id": c["case_id"], "state": wf.case(c["case_id"])["state"]}, status_code=201)

    # ---- webhooks (HMAC + timestamp + nonce, plan §8.5)
    def webhook(request):
        source = request.path_params["source"]
        secret = svc.settings.webhook_secrets.get(source)
        if not secret:
            raise ApiError(404, "E_SOURCE", "unknown webhook source")
        raw = raw_body(request)
        update = None
        if source == "sanctions-list-updated":
            try:
                update = ListUpdate.model_validate_json(raw)
            except ValidationError:
                pass                                           # reported only after the caller has authenticated
            own = update and svc.settings.sanctions_source_secrets.get(update.source_id)
            if own:
                secret = own
            elif prod:                                         # a shared secret does not identify which feed is speaking
                secret = None
        ts, nonce, sig = request.headers.get("x-timestamp", ""), request.headers.get("x-nonce", ""), request.headers.get("x-signature", "")
        try:
            skew = abs(time.time() - float(ts)) if not _frozen() else 0
        except ValueError:
            raise ApiError(401, "E_SIG", "bad timestamp")
        if skew > 300:
            raise ApiError(401, "E_SIG", "timestamp outside the allowed window")
        if not secret:
            raise ApiError(401, "E_SIG", "no per-source secret configured for this list source")
        want = hmac.new(secret.encode(), ts.encode() + b"." + nonce.encode() + b"." + raw, hashlib.sha256).hexdigest()
        if not (sig and hmac.compare_digest(sig, want)):
            METRICS[("webhook", "bad_sig")] += 1
            raise ApiError(401, "E_SIG", "invalid signature")
        if source == "sanctions-list-updated" and update is None:
            ListUpdate.model_validate_json(raw)                # authenticated but malformed: report the field errors (422)
        if st.one("SELECT 1 x FROM nonces WHERE source=? AND nonce=?", (source, nonce)):
            raise ApiError(409, "E_REPLAY", "nonce already used")
        st.insert("nonces", {"source": source, "nonce": nonce, "ts": ts})
        if source == "sanctions-list-updated":
            return sanctions_update(update)
        if source == "vendor-portal":
            d = json.loads(raw or b"{}")
            tenant = d.get("tenant_id", "t_demo")
            st.set_tenant(tenant)
            data = base64.b64decode(d["content_base64"])
            r = wf.upload_document(Actor("vendor-portal", "analyst", tenant), d["case_id"], str(d["filename"]), data)
            return JSONResponse(r)
        raise ApiError(404, "E_SOURCE", "unhandled source")

    def sanctions_update(u: ListUpdate) -> Response:
        by = f"webhook:sanctions:{u.source_id}"
        try:
            content = base64.b64decode(u.content_base64, validate=True)
        except ValueError:
            raise ApiError(400, "E_B64", "content_base64 must be valid base64")
        try:
            result = svc.sanctions.import_list(u.source_id, content, dataset_version=u.dataset_version, published_at=u.published_at,
                                               effective_at=u.effective_at, checksum=u.checksum, signed_by=u.source_id, by=by)
        except ListRejected as e:
            return JSONResponse({"error": {"code": "E_LIST_REJECTED", "message": str(e)}, "version_id": e.version_id}, status_code=422)
        return JSONResponse({**result, **apply_list_change(svc, by)})   # also on an unchanged refresh: it may unblock cases

    def secured(fn, permissions):
        """The single route-level authorization point (table below). Record ownership and gate rules are then enforced by Workflow."""
        def endpoint(request):
            actor = actor_of(request, svc)
            if permissions == ANY_GATE:
                if not svc.policy.decides_any_gate(actor.role):
                    raise ApiError(403, "E_ROLE", f"role '{actor.role}' decides no gate")
            elif not any(svc.policy.role_can(actor.role, p) for p in permissions):
                raise ApiError(403, "E_ROLE", f"role '{actor.role}' lacks permission '{' or '.join(permissions)}'")
            return fn(request)
        endpoint.__name__ = fn.__name__
        return endpoint

    handlers = {
        "cases_create": cases_create, "cases_list": cases_list, "case_get": case_get, "doc_upload": doc_upload, "doc_get": doc_get,
        "claims_list": claims_list, "gate_decide": gate_decide, "screening_decide": screening_decide, "finding_disposition": finding_disposition,
        "finding_dispute": finding_dispute, "question_answer": question_answer, "simple_action": simple_action, "packet_get": packet_get,
        "audit_case": audit_case, "audit_export": audit_export, "vendor_timeline": vendor_timeline, "kpis": kpis, "admin_sanctions": admin_sanctions,
        "admin_sanctions_decide": admin_sanctions_decide, "admin_status": admin_status, "admin_kill": admin_kill, "policy_request": policy_request,
        "policy_eval": policy_eval, "policy_status": policy_status, "policy_signoff": policy_signoff, "policy_approve": policy_approve, "sweep": sweep, "audit_verify": audit_verify, "job_get": job_get,
        "doc_original": doc_original, "doc_review": doc_review, "doc_page_image": doc_page_image, "doc_delete": doc_delete, "evidence_waive": evidence_waive,
        "dev_scenarios": dev_scenarios, "dev_load": dev_load, "admin_jobs": admin_jobs, "llm_status": llm_status, "llm_submit": llm_submit, "llm_review": llm_review, "admin_job_retry": admin_job_retry,
    }
    routes = [Route("/healthz", healthz), Route("/readyz", offload(readyz)), Route("/metrics", offload(metrics))]
    routes += [Route(path, offload(secured(handlers[name], perms)), methods=[method]) for method, path, name, perms in AUTHZ]
    routes.append(Route("/v1/webhooks/{source}", offload(webhook), methods=["POST"]))      # authenticated by HMAC signature
    ui_dir = ROOT / "ui"
    if ui_dir.exists():
        routes.append(Mount("/", StaticFiles(directory=str(ui_dir), html=True), name="ui"))

    allowed_hosts = {h.strip().lower() for h in svc.settings.allowed_hosts.split(",") if h.strip()}

    class Middleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            trace = request.headers.get("x-trace-id", "")[:64] if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", request.headers.get("x-trace-id", "")) else new_id("tr_")
            request.state.trace = trace
            t0 = time.perf_counter()
            try:
                host = request.headers.get("host", "").split(":")[0].lower()
                if allowed_hosts and host not in allowed_hosts:
                    resp = jerr(400, "E_HOST", "host not allowed", trace)
                elif int(request.headers.get("content-length") or 0) > MAX_BODY:           # reject before buffering a huge body
                    resp = jerr(413, "E_SIZE", "request body too large", trace)
                else:
                    with span("http.request", method=request.method):
                        resp = await call_next(request)
            except Exception as e:  # noqa: BLE001
                if not isinstance(e, (ApiError, NotFound, PolicyError, ValidationError)):
                    log("unhandled_error", logging.ERROR, trace_id=trace, path=request.url.path, error=type(e).__name__)
                resp = handle(e, trace)
            dt = time.perf_counter() - t0
            resp.headers["X-Trace-Id"] = trace
            resp.headers["X-Content-Type-Options"] = "nosniff"
            resp.headers["Referrer-Policy"] = "no-referrer"
            resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            resp.headers["Cache-Control"] = "no-store"
            resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            if prod:
                resp.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
            METRICS[(request.method, resp.status_code)] += 1
            if request.url.path.startswith("/v1"):
                LATENCY.observe((request.method, _ID_SEG.sub("/:id", request.url.path)), dt)
                a = getattr(request.state, "actor", None)
                if svc.settings.app_env != "test":
                    log("http", trace_id=trace, method=request.method, path=request.url.path, status=resp.status_code, ms=int(dt * 1000),
                        user=a.user_id if a else None, tenant=a.tenant_id if a else None)
            return resp

    def handle(e: Exception, trace: str) -> Response:
        if isinstance(e, ApiError):
            return jerr(e.status, e.code, e.message, trace, e.headers)
        if isinstance(e, PolicyError):
            return jerr(403 if e.code == "E_ROLE" else 409, e.code, e.message, trace)
        if isinstance(e, NotFound):
            return jerr(404, "E_NOT_FOUND", "not found", trace)
        if isinstance(e, ValidationError):
            return JSONResponse({"error": {"code": "E_VALIDATION", "message": "invalid request", "trace_id": trace,
                                           "details": [{"loc": list(x["loc"]), "msg": x["msg"]} for x in e.errors()]}}, status_code=422)
        if isinstance(e, ScreeningBlocked):
            return jerr(409, "E_SCREENING_BLOCKED", str(e), trace)
        if isinstance(e, QueueFull):
            return jerr(429, "E_QUEUE_FULL", str(e), trace, {"Retry-After": "30"})
        if isinstance(e, KillSwitchActive):
            return jerr(503, "E_KILL_SWITCH", str(e), trace)
        if isinstance(e, BudgetExceeded):
            return jerr(402, "E_BUDGET", str(e), trace)
        if isinstance(e, GatewayError):
            return jerr(502, "E_LLM", "model gateway error", trace)
        return jerr(500, "E_INTERNAL", "internal error", trace)      # details stay in server logs, never in the response

    @contextlib.asynccontextmanager
    async def lifespan(_app):                              # the thread limiter exists only inside the running event loop
        anyio.to_thread.current_default_thread_limiter().total_tokens = svc.settings.api_threads
        yield
        if embedded:
            await anyio.to_thread.run_sync(embedded.stop, svc.settings.job_drain_s)

    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(Middleware)
    app.state.svc = svc
    app.state.embedded_worker = embedded
    app.state.ctx = C
    return app


def _frozen() -> bool:
    from . import util
    return util._NOW_OVERRIDE is not None


def _verified_services(settings: Settings) -> Services:
    """Check the database BEFORE anything reads or writes through it."""
    store = make_store(settings)
    problems = store.preflight(settings.pg_app_role)
    if problems:
        store.close()
        raise RuntimeError("refusing to start; the database does not enforce tenant isolation:\n  - " + "\n  - ".join(problems))
    return Services(settings, store=store)


def create_app() -> Starlette:
    settings = Settings()
    setup_logging(settings.log_level)
    problems = production_problems(settings)
    if problems:                                   # refuse to start insecurely rather than warn and serve
        raise RuntimeError("refusing to start; fix configuration:\n  - " + "\n  - ".join(problems))
    init_tracing(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", ""))
    svc = Services(settings) if not is_production(settings.app_env) else _verified_services(settings)
    if is_production(settings.app_env):                # fail closed: a production API never serves without a valid, current list
        health = svc.sanctions.health()
        if not health["ok"]:
            raise RuntimeError("refusing to start; sanctions screening is not ready (load lists with `python -m vro.cli sanctions import`):\n  - "
                               + "\n  - ".join(health["reasons"]))
    return build_app(svc)
