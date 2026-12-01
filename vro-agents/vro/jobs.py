"""Durable job queue in the application database, shared by every API replica and worker process (ADR-0016).

* Submission and de-duplication are one atomic statement: a partial unique index allows a single live job per (tenant, key).
* A worker claims a job with a compare-and-set update and holds a lease it renews by heartbeat. A job whose lease expires (killed or hung
  worker) is claimed again; the attempt number fences the old owner, which can no longer record a result.
* Failures retry with exponential backoff; a job that exhausts its attempts is DEAD (dead letter) until an administrator re-queues it.
* A wake-up for a job that is already running sets `rerun`, so work that arrives mid-run is never lost.
* Per-tenant concurrency is bounded and the least-served tenant is claimed first.

Statuses: QUEUED -> RUNNING -> DONE | FAILED (not retryable) | DEAD (retries exhausted).
Delivery is at-least-once. Handlers must be idempotent: the workflow commits each stage so that a repeat creates no duplicates.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable

from .obs import log

LIVE = ("QUEUED", "RUNNING")
Handler = Callable[[dict], dict]


class QueueFull(Exception):
    """The tenant has too many queued jobs (backpressure)."""


class Permanent(Exception):
    """Raised by a handler when retrying cannot help."""


class Defer(Exception):
    """Try again later without using up an attempt (for example while a kill switch is on)."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")      # fixed width: compares correctly as text


class JobQueue:
    def __init__(self, store, *, max_attempts: int = 5, lease_s: float = 60.0, backoff_s: float = 5.0, backoff_max_s: float = 600.0,
                 tenant_concurrency: int = 4, max_queued_per_tenant: int = 1000, clock: Callable[[], datetime] = utc_now):
        self.store, self.max_attempts, self.lease_s, self.clock = store, max_attempts, lease_s, clock
        self.backoff_s, self.backoff_max_s = backoff_s, backoff_max_s
        self.tenant_concurrency, self.max_queued = tenant_concurrency, max_queued_per_tenant
        self.wakeup = threading.Event()                       # lets in-process workers react immediately; other processes poll

    @classmethod
    def from_settings(cls, store, s) -> "JobQueue":
        return cls(store, max_attempts=s.job_max_attempts, lease_s=s.job_lease_s, backoff_s=s.job_backoff_s,
                   tenant_concurrency=s.job_tenant_concurrency, max_queued_per_tenant=s.job_max_queued_per_tenant)

    # ------------------------------------------------------------------ producers
    def submit(self, tenant_id: str, kind: str, *, case_id: str | None = None, key: str | None = None, requested_by: str, payload: dict | None = None,
               limit: bool = True) -> dict:
        """Queue work, or return the live job with the same key. `limit=False` is for follow-ups of an action that is already committed."""
        dedup = key or f"{kind}:{case_id or '-'}"
        with self.store.tenant_scope(tenant_id):
            for _ in range(50):
                live = self.store.one("SELECT * FROM jobs WHERE tenant_id=? AND dedup_key=? AND status IN ('QUEUED','RUNNING')", (tenant_id, dedup))
                if live:
                    if live["status"] == "QUEUED":
                        return live
                    if self.store.execute("UPDATE jobs SET rerun=1 WHERE job_id=? AND status='RUNNING'", (live["job_id"],)):
                        return self.store.get("jobs", "job_id", live["job_id"])
                    continue                                  # it finished in between: look again
                if limit and self.store.one("SELECT COUNT(*) n FROM jobs WHERE tenant_id=? AND status='QUEUED'", (tenant_id,))["n"] >= self.max_queued:
                    raise QueueFull(f"more than {self.max_queued} jobs are already queued")
                jid, ts = "job_" + uuid.uuid4().hex[:16], stamp(self.clock())
                inserted = self.store.execute(
                    "INSERT INTO jobs(job_id,tenant_id,case_id,kind,status,requested_by,dedup_key,attempts,max_attempts,rerun,run_after,created_at) "
                    "VALUES(?,?,?,?,'QUEUED',?,?,0,?,0,?,?) ON CONFLICT DO NOTHING",
                    (jid, tenant_id, case_id, kind, requested_by, dedup, self.max_attempts, ts, ts))
                if inserted:
                    if payload is not None:
                        self.store.update("jobs", "job_id", jid, {"payload": payload})
                    self.wakeup.set()
                    return self.store.get("jobs", "job_id", jid)
        raise RuntimeError("could not queue the job: persistent contention")

    def retry(self, tenant_id: str, job_id: str, by: str) -> dict | None:
        """Dead-letter recovery: re-queue a DEAD or FAILED job with fresh attempts. None if there is nothing to re-queue."""
        with self.store.tenant_scope(tenant_id):
            j = self.store.one("SELECT * FROM jobs WHERE job_id=? AND tenant_id=?", (job_id, tenant_id))
            if not j or j["status"] not in ("DEAD", "FAILED"):
                return None
            if self.store.one("SELECT 1 x FROM jobs WHERE tenant_id=? AND dedup_key=? AND status IN ('QUEUED','RUNNING')", (tenant_id, j["dedup_key"])):
                return None
            self.store.execute("UPDATE jobs SET status='QUEUED', attempts=0, error=NULL, run_after=?, finished_at=NULL, lease_owner=NULL, lease_expires=NULL "
                               "WHERE job_id=? AND status IN ('DEAD','FAILED')", (stamp(self.clock()), job_id))
            self.store.audit(tenant_id, by, "human", "JOB_REQUEUED", "job", job_id, {"kind": j["kind"]})
            self.wakeup.set()
            return self.store.get("jobs", "job_id", job_id)

    # ------------------------------------------------------------------ consumers
    def claim(self, worker_id: str, kinds: list[str] | None = None) -> dict | None:
        now = stamp(self.clock())
        ready = "((status='QUEUED' AND run_after<=?) OR (status='RUNNING' AND lease_expires<?))"
        candidates = []
        for tenant in self.store.tenant_ids():
            with self.store.tenant_scope(tenant):
                oldest = self.store.one(f"SELECT MIN(run_after) m FROM jobs WHERE tenant_id=? AND {ready}", (tenant, now, now))["m"]
                if oldest:
                    running = self.store.one("SELECT COUNT(*) n FROM jobs WHERE tenant_id=? AND status='RUNNING' AND lease_expires>=?", (tenant, now))["n"]
                    candidates.append((running, oldest, tenant))
        for _, _, tenant in sorted(candidates):                # fewest running first, then longest waiting
            with self.store.tenant_scope(tenant), self.store.advisory_lock(f"jobs:{tenant}"):      # makes the tenant limit exact
                running = self.store.one("SELECT COUNT(*) n FROM jobs WHERE tenant_id=? AND status='RUNNING' AND lease_expires>=?", (tenant, now))["n"]
                if running >= self.tenant_concurrency:
                    continue
                rows = self.store.query(f"SELECT * FROM jobs WHERE tenant_id=? AND {ready} ORDER BY run_after, created_at LIMIT 20", (tenant, now, now))
                for j in rows:
                    if kinds and j["kind"] not in kinds:
                        continue
                    if j["status"] == "RUNNING" and j["attempts"] >= j["max_attempts"]:
                        self._dead(j, "lease expired on the last attempt (worker lost or hung)")
                        continue
                    expires = stamp(self.clock() + timedelta(seconds=self.lease_s))
                    won = self.store.execute(
                        "UPDATE jobs SET status='RUNNING', attempts=attempts+1, lease_owner=?, lease_expires=?, heartbeat_at=?, started_at=?, rerun=0 "
                        f"WHERE job_id=? AND attempts=? AND {ready}", (worker_id, expires, now, now, j["job_id"], j["attempts"], now, now))
                    if won:
                        if j["status"] == "RUNNING":
                            log("job_lease_taken_over", logging.WARNING, job_id=j["job_id"], previous=j["lease_owner"])
                        return self.store.get("jobs", "job_id", j["job_id"])
        return None

    def _owned(self, job: dict, sets: str, params: tuple) -> int:
        """Update a job only while this claim (owner AND attempt) still holds it."""
        with self.store.tenant_scope(job["tenant_id"]):
            return self.store.execute(f"UPDATE jobs SET {sets} WHERE job_id=? AND status='RUNNING' AND lease_owner=? AND attempts=?",
                                      (*params, job["job_id"], job["lease_owner"], job["attempts"]))

    def heartbeat(self, job: dict) -> bool:
        t = self.clock()
        return bool(self._owned(job, "heartbeat_at=?, lease_expires=?", (stamp(t), stamp(t + timedelta(seconds=self.lease_s)))))

    def complete(self, job: dict, result: dict) -> bool:
        done = "lease_owner=NULL, lease_expires=NULL"
        with self.store.tenant_scope(job["tenant_id"]):
            owned = "job_id=? AND status='RUNNING' AND lease_owner=? AND attempts=?"
            who = (job["job_id"], job["lease_owner"], job["attempts"])
            if self.store.execute(f"UPDATE jobs SET status='DONE', error=NULL, finished_at=?, {done} WHERE {owned} AND rerun=0", (stamp(self.clock()), *who)):
                ok = True
            else:                                              # woken again while running: go round once more
                ok = bool(self.store.execute(f"UPDATE jobs SET status='QUEUED', attempts=0, rerun=0, run_after=?, {done} WHERE {owned}",
                                             (stamp(self.clock()), *who)))
                self.wakeup.set()
            if ok:
                self.store.update("jobs", "job_id", job["job_id"], {"result": result})
        return ok

    def _dead(self, job: dict, error: str) -> None:
        if self.store.execute("UPDATE jobs SET status='DEAD', error=?, finished_at=?, lease_owner=NULL, lease_expires=NULL WHERE job_id=? AND attempts=? "
                              "AND status='RUNNING'", (error[:300], stamp(self.clock()), job["job_id"], job["attempts"])):
            self.store.audit(job["tenant_id"], "system:jobs", "system", "JOB_DEAD_LETTERED", "job", job["job_id"],
                             {"kind": job["kind"], "case_id": job["case_id"], "attempts": job["attempts"], "error": error[:300]})
            log("job_dead", logging.ERROR, job_id=job["job_id"], kind=job["kind"])

    def fail(self, job: dict, error: str, *, retryable: bool = True) -> None:
        with self.store.tenant_scope(job["tenant_id"]):
            if retryable and job["attempts"] >= job["max_attempts"]:
                self._dead(job, error)
            elif retryable:
                delay = min(self.backoff_max_s, self.backoff_s * 2 ** (job["attempts"] - 1))
                self._owned(job, "status='QUEUED', error=?, run_after=?, lease_owner=NULL, lease_expires=NULL",
                            (error[:300], stamp(self.clock() + timedelta(seconds=delay))))
            else:
                self._owned(job, "status='FAILED', error=?, finished_at=?, lease_owner=NULL, lease_expires=NULL", (error[:300], stamp(self.clock())))

    def release(self, job: dict, delay_s: float = 0.0, reason: str | None = None) -> bool:
        """Hand a claimed job back without counting the attempt (shutdown, kill switch)."""
        return bool(self._owned(job, "status='QUEUED', attempts=attempts-1, error=?, run_after=?, lease_owner=NULL, lease_expires=NULL",
                                (reason, stamp(self.clock() + timedelta(seconds=delay_s)))))

    # ------------------------------------------------------------------ observability
    def stats(self) -> dict:
        """Per tenant: counts by status, age of the oldest waiting job, retries spent."""
        now, out = self.clock(), {}
        for tenant in self.store.tenant_ids():
            with self.store.tenant_scope(tenant):
                rows = self.store.query("SELECT status, COUNT(*) n, MIN(created_at) oldest, SUM(CASE WHEN attempts>1 THEN attempts-1 ELSE 0 END) retries "
                                        "FROM jobs WHERE tenant_id=? GROUP BY status", (tenant,))
            if not rows:
                continue
            by = {r["status"]: r for r in rows}
            waiting = by.get("QUEUED", {}).get("oldest")
            out[tenant] = {"counts": {s: r["n"] for s, r in by.items()}, "retries": sum(int(r["retries"] or 0) for r in rows),
                           "oldest_queued_age_s": max(0.0, (now - datetime.fromisoformat(waiting)).total_seconds()) if waiting else 0.0}
        return out


class Worker:
    """Runs jobs with bounded concurrency. `stop()` drains: no new claims, running jobs get `drain_s`, the rest are handed back."""

    def __init__(self, queue: JobQueue, handlers: dict[str, Handler], *, concurrency: int = 4, poll_s: float = 0.5, worker_id: str | None = None,
                 on_tick: Callable[[], None] | None = None, limits: dict[str, int] | None = None):
        self.q, self.handlers, self.concurrency, self.poll_s = queue, handlers, max(1, concurrency), poll_s
        self.id = worker_id or "w_" + uuid.uuid4().hex[:10]
        self.on_tick = on_tick
        self.limits = limits or {}                             # kind -> most jobs of that kind running at once in this process
        self._claiming = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._active: dict[str, dict] = {}
        self._lock = threading.Lock()

    def run_one(self) -> bool:
        """Claim and execute one job in the calling thread. False when nothing was ready."""
        with self._claiming:                                   # one claim at a time keeps the per-kind limits exact
            with self._lock:
                running = [j["kind"] for j in self._active.values()]
            kinds = [k for k in self.handlers if running.count(k) < self.limits.get(k, self.concurrency)]
            job = self.q.claim(self.id, kinds) if kinds else None
            if not job:
                return False
            with self._lock:
                self._active[job["job_id"]] = job
        finished = threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(job, finished), daemon=True)
        beat.start()
        try:
            with self.q.store.tenant_scope(job["tenant_id"]):
                result = self.handlers[job["kind"]](job)
            if not self.q.complete(job, result):
                log("job_result_discarded", logging.WARNING, job_id=job["job_id"], reason="lease lost")
        except Defer as e:
            self.q.release(job, delay_s=max(self.q.backoff_s, 1.0), reason=str(e)[:200])
        except Exception as e:  # noqa: BLE001
            log("job_failed", logging.WARNING, job_id=job["job_id"], error=type(e).__name__, attempt=job["attempts"])
            # exception type and a short message only: messages can carry user data; a traceback never goes into the database
            self.q.fail(job, f"{type(e).__name__}: {str(e)[:200]}", retryable=not isinstance(e, Permanent))
        finally:
            finished.set()
            with self._lock:
                self._active.pop(job["job_id"], None)
        return True

    def _heartbeat(self, job: dict, finished: threading.Event) -> None:
        while not finished.wait(self.q.lease_s / 3):
            try:
                if not self.q.heartbeat(job):
                    return
            except Exception as e:  # noqa: BLE001 - a missed beat is recoverable; the lease outlives several
                log("job_heartbeat_failed", logging.WARNING, job_id=job["job_id"], error=type(e).__name__)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self.on_tick:
                    self.on_tick()
                if self.run_one():
                    continue
            except Exception as e:  # noqa: BLE001 - database outage: keep polling
                log("worker_error", logging.ERROR, error=type(e).__name__)
            self.q.wakeup.wait(self.poll_s)
            self.q.wakeup.clear()

    def start(self) -> "Worker":
        self._threads = [threading.Thread(target=self._loop, name=f"vro-job-{i}", daemon=True) for i in range(self.concurrency)]
        for t in self._threads:
            t.start()
        return self

    def stop(self, drain_s: float = 30.0) -> int:
        """Returns how many unfinished jobs were handed back to the queue."""
        self._stop.set()
        self.q.wakeup.set()
        deadline = time.monotonic() + drain_s
        for t in self._threads:
            t.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            unfinished = list(self._active.values())
        return sum(self.q.release(j, reason="worker shut down") for j in unfinished)
