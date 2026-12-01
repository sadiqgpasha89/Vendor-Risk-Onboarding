"""Apply a sanctions list change to every tenant: stale affected claims, re-screen live cases, create review tasks."""
from __future__ import annotations

import logging

from .agents.services import Services
from .obs import log
from .workflow import Workflow


def apply_list_change(svc: Services, by: str) -> dict:
    wf = Workflow(svc)
    out: dict = {"cases_needing_review": [], "stale_claims": 0, "failed_tenants": []}
    for tenant in svc.store.tenant_ids():
        try:
            if svc.settings.job_mode == "queue":            # one re-screen job per tenant; a newer change re-runs a running one
                out.setdefault("queued_jobs", []).append(svc.jobs.submit(tenant, "rescreen", requested_by=by, limit=False)["job_id"])
                continue
            r = rescreen_tenant(svc, wf, tenant, by)
            out["stale_claims"] += r["stale_claims"]
            out["cases_needing_review"] += r["cases_needing_review"]
        except Exception as e:  # noqa: BLE001 - one tenant must not stop the others; approval re-checks list versions anyway
            log("rescreen_failed", logging.ERROR, tenant=tenant, error=type(e).__name__)
            out["failed_tenants"].append(tenant)
    return out


def rescreen_tenant(svc: Services, wf: Workflow, tenant: str, by: str) -> dict:
    versions = {}
    for sid in svc.sanctions.required():
        row = svc.sanctions.active(sid)
        if row:
            versions[("list", row["list_name"])] = row["entity_checksum"][:16]
    with svc.store.tenant_scope(tenant):
        stale = svc.ledger.run_staleness(tenant, sources=versions)
        flagged = wf.rescreen_active(tenant)
        svc.store.audit(tenant, by, "system", "SANCTIONS_RESCREEN", "tenant", tenant,
                        {"versions": svc.sanctions.current_versions(), "stale_claims": len(stale), "cases_needing_review": flagged})
    return {"stale_claims": len(stale), "cases_needing_review": flagged}
