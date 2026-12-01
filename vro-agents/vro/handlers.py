"""What each job kind does. Handlers are idempotent: delivery is at-least-once."""
from __future__ import annotations

from pydantic import ValidationError

from .agents.services import Services
from .jobs import Defer, Permanent
from .llm_gateway import BudgetExceeded, KillSwitchActive
from .policy import PolicyError
from .workflow import NotFound, Workflow


def build_handlers(svc: Services, wf: Workflow) -> dict:
    def guarded(fn):
        def run(job: dict) -> dict:
            svc.refresh_policy()                     # another process may have activated a different policy pack
            try:
                return fn(job)
            except KillSwitchActive as e:
                raise Defer(str(e)) from e
            except (PolicyError, NotFound, BudgetExceeded, ValidationError) as e:
                raise Permanent(f"{type(e).__name__}: {e}") from e
        return run

    def advance(job: dict) -> dict:
        return {"state": wf.advance(job["case_id"])["state"]}

    def rescreen(job: dict) -> dict:
        from .relist import rescreen_tenant
        return rescreen_tenant(svc, wf, job["tenant_id"], job["requested_by"])

    def document(job: dict) -> dict:
        out = wf.process_document(job["case_id"], job["payload"]["doc_id"], final=job["attempts"] >= job["max_attempts"])
        wf._continue(job["case_id"])                   # also after a repeat: the earlier attempt may have stopped right after committing
        return {"doc_id": out["doc_id"], "status": out["status"]}

    def sweep(job: dict) -> dict:
        return wf.sweep(job["tenant_id"])

    return {kind: guarded(fn) for kind, fn in (("advance", advance), ("document", document), ("rescreen", rescreen), ("sweep", sweep))}
