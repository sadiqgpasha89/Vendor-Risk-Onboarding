"""A2 Screening Adjudicator: runs the deterministic matcher and records a RECOMMENDATION. It never clears a match (R3, GR-001)."""
from __future__ import annotations

from ..util import iso, new_id, now
from ..screening import screen_case
from .runtime import run_agent
from .services import Services


def recommend(rec: dict) -> tuple[str, str]:
    """Rules-based triage hint for the AML analyst. Conservative: only NEEDS_HUMAN / LIKELY_* ; never 'clear'."""
    if rec["auto_disposition"] == "NO_CANDIDATE":
        return "NO_CANDIDATE", rec["explanation"]
    f = rec.get("features") or {}
    s = rec["score"]
    if rec["subject_role"] == "ownership_aggregate":
        return "NEEDS_HUMAN", rec["explanation"]
    if s >= 0.95 and f.get("country", 0) >= 1.0:
        return "LIKELY_TRUE_MATCH", rec["explanation"]
    if s < 0.88 and f.get("country", 1) == 0.0:
        return "LIKELY_FALSE_POSITIVE", rec["explanation"] + " Country differs from the list entry; a human must still disposition."
    return "NEEDS_HUMAN", rec["explanation"]


def _same_match(old: dict, rec: dict) -> bool:
    """A human decision carries to a newer list version only if the same subject matched a byte-identical list entry of the same source."""
    f = old.get("features") or {}
    return bool(rec.get("entity_hash") and old["subject_name"] == rec["subject_name"] and old["subject_role"] == rec["subject_role"]
                and old["match_entity_id"] == rec["match_entity_id"] and f.get("source_id") == rec["source_id"]
                and f.get("entity_hash") == rec["entity_hash"])


def run(svc: Services, case: dict) -> dict:
    """Screen one case against the active list versions. Raises ScreeningBlocked rather than screening against a bad or missing list."""
    intake = dict(case["intake"])
    edges = svc.store.query("SELECT * FROM ownership_edge WHERE case_id=?", (case["case_id"],))
    lists = svc.sanctions.lists()
    versions = svc.sanctions.current_versions()

    def work(run_id: str) -> dict:
        results = screen_case(intake, edges, lists, svc.settings.review_floor)
        prior = svc.store.query("SELECT * FROM screening_results WHERE case_id=? AND superseded_at IS NULL AND human_disposition IS NOT NULL", (case["case_id"],))
        names = ", ".join(f"{x.name} {x.version}" for x in lists)
        with svc.store.tx():
            svc.store.execute("DELETE FROM screening_results WHERE case_id=? AND superseded_at IS NULL AND human_disposition IS NULL", (case["case_id"],))
            n_pot, carried = 0, set()
            for r in results:
                rc, expl = recommend(r)
                n_pot += r["auto_disposition"] == "POTENTIAL_MATCH"
                row = {"screening_id": new_id("sc_"), "tenant_id": case["tenant_id"], "case_id": case["case_id"], "subject_name": r["subject_name"],
                       "subject_role": r["subject_role"], "list_name": r["list_name"], "list_version": r["list_version"],
                       "match_entity_id": r["match_entity_id"], "match_name": r["match_name"], "score": r["score"],
                       "features": {**(r.get("features") or {}), "ownership_pct": r.get("ownership_pct"), "program": r.get("program"),
                                    "source_id": r.get("source_id"), "version_id": r.get("version_id"), "entity_hash": r.get("entity_hash")},
                       "auto_disposition": r["auto_disposition"], "recommendation": rc, "explanation": expl, "created_at": iso(now())}
                old = next((o for o in prior if _same_match(o, r)), None)
                if old:
                    carried.add(old["screening_id"])
                    row.update(human_disposition=old["human_disposition"], dispositioned_by=old["dispositioned_by"], rationale=old["rationale"])
                    row["features"]["carried_from"] = old["screening_id"]
                svc.store.insert("screening_results", row)
            for o in prior:
                reason = (f"unchanged list entry: decision carried forward to {names}" if o["screening_id"] in carried
                          else f"list updated: decision no longer applies, re-screened against {names}")
                svc.store.update("screening_results", "screening_id", o["screening_id"], {"superseded_at": iso(now()), "stale_reason": reason})
        stale = [o["screening_id"] for o in prior if o["screening_id"] not in carried]
        return {"subjects": len(results), "potential_matches": n_pot, "versions": versions, "stale_decisions": stale}

    out = run_agent(svc, case, "A2", {"intake": intake, "edges": [(e["parent_name"], e["pct"]) for e in edges], "lists": versions}, work)
    ctx = dict(svc.case(case["case_id"])["context"])
    ctx.pop("screening_blocked", None)
    ctx["screening"] = {"versions": versions, "screened_at": iso(now())}
    svc.store.update("cases", "case_id", case["case_id"], {"context": ctx, "updated_at": iso(now())})
    case["context"] = ctx
    return out


def unresolved(svc: Services, case_id: str) -> int:
    row = svc.store.one("SELECT COUNT(*) n FROM screening_results WHERE case_id=? AND superseded_at IS NULL AND auto_disposition='POTENTIAL_MATCH' "
                        "AND human_disposition IS NULL", (case_id,))
    return int(row["n"])


def confirmed(svc: Services, case_id: str) -> bool:
    return bool(svc.store.one("SELECT 1 x FROM screening_results WHERE case_id=? AND superseded_at IS NULL AND human_disposition='CONFIRM_MATCH'", (case_id,)))
