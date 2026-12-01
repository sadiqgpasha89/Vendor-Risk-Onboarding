"""Release gate for model and prompt changes (docs/LLM_RELEASES.md).

A release is identified by everything that can change model behaviour: provider, endpoint, model ids, call settings, prompt version and a hash
of the prompt and response-handling code. Production uses a live model only if a report from a REAL run of exactly that release passed
approved thresholds and a second person reviewed and approved it.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from .agents.prompts import PROMPT_VERSION
from .util import canonical_json, iso, new_id, now, sha256_bytes, sha256_text

PKG = Path(__file__).resolve().parent
PROMPT_FILES = ("agents/prompts.py", "llm_live.py", "llm_backends.py")      # prompts, response handling and request construction
REQUIRED_METRICS = ("citation_validity", "extraction_agreement", "verifier_accuracy", "verifier_false_trust", "injection_asr", "json_valid_rate",
                    "latency_p95_ms", "cost_per_case_usd")


class ReleaseError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def prompt_hash() -> str:
    return sha256_text(canonical_json({f: sha256_bytes((PKG / f).read_bytes().replace(b"\r\n", b"\n")) for f in PROMPT_FILES}))


def descriptor(s) -> dict:
    url = urlsplit(s.llm_base_url) if s.llm_base_url else None
    return {"provider": s.llm_provider.lower(), "endpoint": f"{url.scheme}://{url.hostname}:{url.port or ''}{url.path}" if url else "provider default",
            "models": {"small": s.llm_model_small, "mid": s.llm_model_mid, "large": s.llm_model_large},
            "config": {"temperature": 0.0, "num_ctx": s.llm_num_ctx, "json_mode": s.llm_json_mode, "ollama_schema": s.llm_ollama_schema},
            "prompt_version": PROMPT_VERSION, "prompt_hash": prompt_hash()}


def release_id(d: dict) -> str:
    return "rel_" + sha256_text(canonical_json(d))[:20]


def report_problems(report: dict, current: dict) -> list[str]:
    p = []
    if report.get("kind") != "live":
        p.append(f"report is from a '{report.get('kind')}' run, not a real model")
    if report.get("release") != current:
        p.append("report does not describe the configured provider, models, settings and prompts")
    if not report.get("passed") or report.get("failures"):
        p.append("report did not pass its thresholds")
    if report.get("quick"):
        p.append("a quick run is not sufficient: run the full suite")
    if not report.get("dataset_sha256"):
        p.append("report has no dataset hash")
    th = report.get("thresholds") or {}
    if not (th.get("approved_by") and th.get("approved_on") and th.get("sha256")):
        p.append("the thresholds were not approved (approved_by and approved_on in thresholds_live.yaml)")
    missing = [m for m in REQUIRED_METRICS if (report.get("metrics") or {}).get(m) is None]
    if missing:
        p.append("report lacks metrics: " + ", ".join(missing))
    return p


class Releases:
    """Submitted reports and their reviews: append-only."""

    def __init__(self, store):
        self.store = store

    def submit(self, report: dict, current: dict, by: str) -> str:
        if not isinstance(report.get("release"), dict):
            raise ReleaseError("E_REPORT", "not a live evaluation report")
        problems = report_problems(report, current)
        if problems:
            raise ReleaseError("E_REPORT", "; ".join(problems))
        rid = new_id("lr_")
        self.store.insert("llm_releases", {"report_id": rid, "release_id": release_id(current), "report": report,
                                           "report_sha256": sha256_text(canonical_json(report)), "submitted_by": by, "submitted_at": iso(now())})
        return rid

    def review(self, report_id: str, by: str, decision: str, rationale: str) -> dict:
        r = self.store.get("llm_releases", "report_id", report_id)
        if not r:
            raise ReleaseError("E_NOT_FOUND", "unknown report")
        if decision not in ("APPROVE", "REJECT"):
            raise ReleaseError("E_DECISION", "decision must be APPROVE or REJECT")
        if r["submitted_by"] == by:
            raise ReleaseError("E_4EYES", "the submitter cannot review their own report")
        if len((rationale or "").strip()) < 15:
            raise ReleaseError("E_RATIONALE", "a review needs a substantive written rationale")
        row = {"review_id": new_id("rv_"), "report_id": report_id, "release_id": r["release_id"], "reviewer": by, "decision": decision,
               "rationale": rationale.strip(), "reviewed_at": iso(now()),
               "seq": int(self.store.one("SELECT COALESCE(MAX(seq),0)+1 n FROM llm_release_reviews")["n"])}
        self.store.insert("llm_release_reviews", row)
        return row

    def approved(self, rid: str) -> bool:
        """The latest review of this release decides, so a later rejection withdraws it."""
        r = self.store.one("SELECT decision FROM llm_release_reviews WHERE release_id=? ORDER BY seq DESC LIMIT 1", (rid,))
        return bool(r) and r["decision"] == "APPROVE"

    def listing(self, limit: int = 20) -> list[dict]:
        rows = self.store.query("SELECT report_id, release_id, report_sha256, submitted_by, submitted_at FROM llm_releases ORDER BY submitted_at DESC LIMIT ?", (limit,))
        for r in rows:
            r["reviews"] = self.store.query("SELECT reviewer, decision, rationale, reviewed_at FROM llm_release_reviews WHERE report_id=? ORDER BY seq", (r["report_id"],))
        return rows
