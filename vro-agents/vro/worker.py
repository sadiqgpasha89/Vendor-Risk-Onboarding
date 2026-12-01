"""Worker process: `python -m vro.worker`. Runs queued jobs; scale by running more of these against the same database.

SIGTERM/SIGINT stop claiming, give running jobs JOB_DRAIN_S seconds, then hand the rest back to the queue.
"""
from __future__ import annotations

import os
import signal
import sys
import threading
from pathlib import Path

from .agents.services import Services
from .config import Settings, is_production
from .handlers import build_handlers
from .jobs import Worker
from .obs import init_tracing, log, setup_logging
from .security import production_problems
from .store import make_store
from .workflow import Workflow

ALIVE_FILE = Path(os.environ.get("VRO_WORKER_ALIVE_FILE", "/tmp/vro-worker-alive"))   # touched while polling: used by health checks


def build_worker(svc: Services, **kw) -> Worker:
    wf = Workflow(svc)
    return Worker(svc.jobs, build_handlers(svc, wf), concurrency=kw.pop("concurrency", svc.settings.job_workers),
                  limits={"document": svc.settings.job_document_concurrency}, **kw)


def main() -> int:
    settings = Settings()
    settings.job_mode = "queue"                      # inside a worker every follow-up goes back through the queue
    setup_logging(settings.log_level)
    problems = production_problems(settings)
    store = None
    if not problems and is_production(settings.app_env):
        store = make_store(settings)
        problems = store.preflight(settings.pg_app_role)
    if problems:
        raise SystemExit("refusing to start; fix configuration:\n  - " + "\n  - ".join(problems))
    init_tracing(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", ""))
    svc = Services(settings, store=store)
    worker = build_worker(svc, on_tick=ALIVE_FILE.touch).start()
    log("worker_started", worker_id=worker.id, concurrency=worker.concurrency)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    returned = worker.stop(settings.job_drain_s)
    log("worker_stopped", worker_id=worker.id, handed_back=returned)
    return 0


if __name__ == "__main__":
    sys.exit(main())
