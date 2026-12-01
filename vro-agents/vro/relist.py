"""Apply a sanctions list change to every tenant: stale affected claims, re-screen live cases, create review tasks."""
from __future__ import annotations

import logging

from .agents.services import Services
from .obs import log
from .workflow import Workflow


def apply_list_change(svc: Services, by: str) -> dict:
    wf = Workflow(svc)
    out: dict = {"cases_needing_review": [], "stale_claims": 0, "failed_tenants": []}
    versions = {}
    for sid in svc.sanctions.required():
        row = svc.sanctions.active(sid)
        if row:
            versions[("list", row["list_name"])] = row["entity_checksum"][:16]
    for tenant in svc.store.tenant_ids():
        try:
            with svc.store.tenant_scope(tenant):
                stale = svc.ledger.run_staleness(tenant, sources=versions)
                flagged = wf.rescreen_active(tenant)
                svc.store.audit(tenant, by, "system", "SANCTIONS_RESCREEN", "tenant", tenant,
                                {"versions": svc.sanctions.current_versions(), "stale_claims": len(stale), "cases_needing_review": flagged})
            out["stale_claims"] += len(stale)
            out["cases_needing_review"] += flagged
        except Exception as e:  # noqa: BLE001 - one tenant must not stop the others; approval re-checks list versions anyway
            log("rescreen_failed", logging.ERROR, tenant=tenant, error=type(e).__name__)
            out["failed_tenants"].append(tenant)
    return out
