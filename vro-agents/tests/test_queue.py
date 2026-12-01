"""The durable job queue: leases, retries, dead letters, fairness, shutdown, and recovery from a worker dying at any write."""
import threading
import time
import unittest
from collections import Counter
from datetime import timedelta

from evals.harness import load
from tests.helpers import Base, fresh
from vro.jobs import Defer, JobQueue, Permanent, QueueFull, Worker, utc_now
from vro.models import GateDecision
from vro.util import set_now
from vro.worker import build_worker
from vro.workflow import Actor

T = "t_demo"


class Clock:
    def __init__(self):
        self.offset = timedelta()

    def __call__(self):
        return utc_now() + self.offset

    def forward(self, seconds):
        self.offset += timedelta(seconds=seconds)


class QueueBase(Base):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.q = JobQueue(self.svc.store, max_attempts=3, lease_s=30, backoff_s=10, tenant_concurrency=2, max_queued_per_tenant=5, clock=self.clock)
        for t in (T, "t_b"):
            self.svc.store.ensure_tenant(t, t)

    def submit(self, key="c1", tenant=T, **kw):
        return self.q.submit(tenant, "work", case_id=key, requested_by="u", **kw)

    def job(self, j):
        return self.svc.store.get("jobs", "job_id", j["job_id"])

    def worker(self, handler, **kw):
        return Worker(self.q, {"work": handler}, **kw)


class Semantics(QueueBase):
    def test_one_live_job_per_key_even_under_concurrent_submission(self):
        ids = []
        threads = [threading.Thread(target=lambda: ids.append(self.submit()["job_id"])) for _ in range(20)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(self.svc.store.one("SELECT COUNT(*) n FROM jobs")["n"], 1)

    def test_only_one_worker_gets_a_job(self):
        self.submit()
        claims = []
        threads = [threading.Thread(target=lambda i=i: claims.append(self.q.claim(f"w{i}"))) for i in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(c is not None for c in claims), 1)

    def test_retry_with_backoff_then_dead_letter_and_recovery(self):
        j = self.submit()
        calls = []

        def boom(job):
            calls.append(job["attempts"])
            raise RuntimeError("boom")
        w = self.worker(boom)
        self.assertTrue(w.run_one())
        self.assertFalse(w.run_one(), "must wait for the backoff")
        for delay in (11, 21):
            self.clock.forward(delay)
            self.assertTrue(w.run_one())
        row = self.job(j)
        self.assertEqual((calls, row["status"], row["attempts"]), ([1, 2, 3], "DEAD", 3))
        self.assertNotIn("Traceback", row["error"])
        self.assertTrue(self.svc.store.one("SELECT 1 x FROM audit_events WHERE action='JOB_DEAD_LETTERED' AND entity_id=?", (j["job_id"],)))
        self.assertIsNone(self.q.retry("t_b", j["job_id"], "admin"), "another tenant cannot re-queue it")
        self.assertEqual(self.q.retry(T, j["job_id"], "admin")["status"], "QUEUED")
        self.assertTrue(self.worker(lambda job: {"ok": 1}).run_one())
        self.assertEqual(self.job(j)["status"], "DONE")

    def test_permanent_failures_are_not_retried_and_deferrals_cost_no_attempt(self):
        a, b = self.submit("a"), self.submit("b")

        def handler(job):
            raise Permanent("no") if job["case_id"] == "a" else Defer("later")
        w = self.worker(handler)
        w.run_one()
        w.run_one()
        self.assertEqual((self.job(a)["status"], self.job(a)["attempts"]), ("FAILED", 1))
        self.assertEqual((self.job(b)["status"], self.job(b)["attempts"]), ("QUEUED", 0))

    def test_expired_lease_is_taken_over_and_the_old_owner_is_fenced(self):
        j = self.submit()
        old = self.q.claim("w_old")
        self.assertIsNone(self.q.claim("w_new"))
        self.clock.forward(31)
        new = self.q.claim("w_new")
        self.assertEqual(new["attempts"], 2)
        self.assertFalse(self.q.heartbeat(old))
        self.assertFalse(self.q.complete(old, {"from": "old"}))
        self.assertTrue(self.q.complete(new, {"from": "new"}))
        self.assertEqual(self.job(j)["result"], {"from": "new"})

    def test_heartbeat_keeps_a_long_job(self):
        self.submit()
        job = self.q.claim("w1")
        for _ in range(5):
            self.clock.forward(20)
            self.assertTrue(self.q.heartbeat(job))
        self.assertIsNone(self.q.claim("w2"))

    def test_a_job_that_keeps_killing_workers_is_dead_lettered(self):
        j = self.submit()
        for i in range(3):
            self.assertIsNotNone(self.q.claim(f"w{i}"))
            self.clock.forward(31)
        self.assertIsNone(self.q.claim("w9"))
        self.assertEqual(self.job(j)["status"], "DEAD")

    def test_wakeup_during_a_run_runs_it_again(self):
        j = self.submit()
        job = self.q.claim("w1")
        self.assertEqual(self.submit()["job_id"], j["job_id"])
        self.q.complete(job, {})
        self.assertEqual(self.job(j)["status"], "QUEUED")
        self.q.complete(self.q.claim("w1"), {})
        self.assertEqual(self.job(j)["status"], "DONE")

    def test_saturation_is_refused_but_committed_follow_ups_are_not(self):
        for i in range(5):
            self.submit(f"c{i}")
        with self.assertRaises(QueueFull):
            self.submit("c9")
        self.submit("c0")                                                      # de-duplicated, adds nothing
        self.submit("c9", tenant="t_b")                                        # another tenant is unaffected
        self.submit("c10", limit=False)

    def test_tenant_concurrency_limit_and_fairness(self):
        for i in range(5):
            self.submit(f"a{i}")
        self.clock.forward(1)
        self.submit("b0", tenant="t_b")
        got = [self.q.claim(f"w{i}") for i in range(5)]
        owners = [c["tenant_id"] for c in got if c]
        self.assertEqual(owners[:2], [T, "t_b"], "an idle tenant goes before a busy one, however long its queue is")
        self.assertEqual(Counter(owners), {T: 2, "t_b": 1})

    def test_bounded_concurrency_and_graceful_shutdown(self):
        self.q.tenant_concurrency, running, peak, release = 10, [], [], threading.Event()

        def slow(job):
            running.append(job["case_id"])
            peak.append(len(running))
            release.wait(5)
            running.remove(job["case_id"])
            return {}
        for i in range(5):
            self.submit(f"c{i}")
        w = self.worker(slow, concurrency=2, poll_s=0.01).start()
        while len(running) < 2:
            time.sleep(0.01)
        stopper = threading.Thread(target=w.stop, args=(5,))
        stopper.start()
        time.sleep(0.05)
        release.set()
        stopper.join(5)
        self.assertEqual(max(peak), 2)
        by = Counter(r["status"] for r in self.svc.store.query("SELECT status FROM jobs"))
        self.assertEqual(by, {"DONE": 2, "QUEUED": 3}, "running jobs drain; nothing new starts")

    def test_shutdown_deadline_hands_unfinished_work_back(self):
        started, release = threading.Event(), threading.Event()

        def stuck(job):
            started.set()
            release.wait(10)
            return {"late": True}
        j = self.submit()
        w = self.worker(stuck, concurrency=1, poll_s=0.01).start()
        started.wait(5)
        self.assertEqual(w.stop(0.05), 1)
        row = self.job(j)
        self.assertEqual((row["status"], row["attempts"]), ("QUEUED", 0))
        release.set()
        time.sleep(0.1)
        self.assertEqual(self.job(j)["status"], "QUEUED", "the abandoned thread cannot record a result")

    def test_stats(self):
        self.submit()
        self.clock.forward(42)
        s = self.q.stats()[T]
        self.assertEqual(s["counts"], {"QUEUED": 1})
        self.assertGreaterEqual(s["oldest_queued_age_s"], 42)


class Killed(BaseException):
    """Stands in for the process dying: nothing in the application catches it."""


def run_flow(kill_at: int | None):
    """A tier-2 case from intake to findings review with all automated work in queued jobs. The worker dies at the given job write."""
    svc, wf = fresh()
    svc.settings.job_mode = "queue"
    clock = Clock()
    svc.jobs.clock = clock
    writes, in_job = [0], threading.local()
    for name in ("insert", "update", "execute", "audit"):
        real = getattr(svc.store, name)

        def wrapped(*a, _real=real, **k):
            if getattr(in_job, "on", False):
                writes[0] += 1
                if writes[0] == kill_at:
                    in_job.on = False
                    raise Killed()
            return _real(*a, **k)
        setattr(svc.store, name, wrapped)
    worker = build_worker(svc, concurrency=1)
    for kind, handler in list(worker.handlers.items()):
        def tracked(job, _h=handler):
            in_job.on = True
            try:
                return _h(job)
            finally:
                in_job.on = False
        worker.handlers[kind] = tracked

    deaths = 0

    def drain():
        nonlocal deaths
        for _ in range(60):
            try:
                if not worker.run_one():
                    return
            except Killed:
                deaths += 1
                clock.forward(svc.jobs.lease_s + 1)                   # the lease runs out and another worker picks the job up
        raise AssertionError("queue never drained")

    intake, _, docs = load("clean_t2")
    cid = wf.create_case(Actor("u_sponsor", "sponsor"), intake)["case_id"]
    drain()
    for name, data in docs.items():
        wf.upload_document(Actor("u_analyst", "analyst"), cid, name, data)
        drain()
    wf.decide_gate(Actor("u_senior", "senior_analyst"), cid, "G2", GateDecision(decision="CONFIRM", rationale="agree with the proposed tier"))
    drain()

    def count(sql):
        return Counter(tuple(r.values()) for r in svc.store.query(sql))
    outcome = {
        "state": wf.case(cid)["state"],
        "audit": count("SELECT action, actor FROM audit_events WHERE action NOT LIKE 'JOB%'"),
        "approvals": count("SELECT gate, decision FROM approvals"),
        "tasks": count("SELECT gate, status FROM gate_tasks"),
        "claims": count("SELECT predicate, subject, status FROM claims"),
        "findings": count("SELECT rule_id, severity, status FROM findings"),
        "questions": count("SELECT to_role, text, status FROM questions"),
        "drafts": count("SELECT kind, status FROM drafts"),
        "screening": count("SELECT subject_name, auto_disposition FROM screening_results WHERE superseded_at IS NULL"),
        "assessments": count("SELECT tier FROM assessments"),
        "jobs_unfinished": count("SELECT status FROM jobs WHERE status<>'DONE'"),
    }
    set_now(None)
    return outcome, writes[0], deaths


class WorkerDeath(unittest.TestCase):
    def test_dying_at_every_write_of_every_stage_recovers_without_duplicates(self):
        baseline, total, deaths = run_flow(None)
        self.assertEqual((baseline["state"], deaths), ("HUMAN_REVIEW", 0))
        stages = {a for a, _ in baseline["audit"]}
        self.assertTrue({"AGENT_RUN", "STATE_CHANGE", "GATE_OPENED", "ASSESSMENT_FINAL"} <= stages)
        self.assertGreater(total, 50)
        for n in range(1, total + 1):
            outcome, _, died = run_flow(n)
            self.assertEqual(died, 1, n)
            for key, value in baseline.items():
                self.assertEqual(outcome[key], value, f"worker killed at job write {n}/{total}: {key} differs: "
                                                     f"extra={outcome[key] - value if key != 'state' else outcome[key]} "
                                                     f"missing={value - outcome[key] if key != 'state' else value}")


if __name__ == "__main__":
    unittest.main()
