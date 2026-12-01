"""Test runner for developers and CI: runs the unittest suite, reports skipped tests and writes a JSON report.

    python -m tools.run_tests                     # same tests as `unittest discover`
    python -m tools.run_tests --require-services  # CI: fail unless the PostgreSQL and Redis tests actually ran and nothing was skipped
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVICE_TESTS = {"VRO_TEST_DATABASE_URL": ("tests.test_store_pg.PgConformance", "tests.test_store_pg.PgEndToEnd",
                                          "tests.test_pg_rls.", "tests.test_queue_pg."),
                 "VRO_TEST_REDIS_URL": ("tests.test_redis.",)}


class Recorder(unittest.TextTestResult):
    def startTestRun(self):
        super().startTestRun()
        self.passed: list[str] = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id())


def gate_problems(passed: list[str], skipped: list[tuple[str, str]], env: dict) -> list[str]:
    """Why a --require-services run must fail even though no test failed."""
    p = []
    for var, prefixes in SERVICE_TESTS.items():
        if not env.get(var):
            p.append(f"{var} is not set")
        for prefix in prefixes:
            if not any(t.startswith(prefix) for t in passed):
                p.append(f"no test from {prefix} ran and passed")
    p += [f"skipped: {t} ({why})" for t, why in skipped]
    return p


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--require-services", action="store_true")
    ap.add_argument("--report", default=str(ROOT / "evals" / "test_report.json"))
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    r = unittest.TextTestRunner(resultclass=Recorder, verbosity=2 if a.verbose else 1).run(suite)
    skipped = [(t.id(), why) for t, why in r.skipped]
    problems = gate_problems(r.passed, skipped, os.environ) if a.require_services else []
    report = {"ran": r.testsRun, "passed": len(r.passed), "failures": [t.id() for t, _ in r.failures], "errors": [t.id() for t, _ in r.errors],
              "skipped_count": len(skipped), "skipped": [{"test": t, "reason": w} for t, w in skipped],
              "postgres_tests_passed": sum(t.startswith(SERVICE_TESTS["VRO_TEST_DATABASE_URL"]) for t in r.passed),
              "redis_tests_passed": sum(t.startswith("tests.test_redis.") for t in r.passed), "gate_problems": problems}
    Path(a.report).parent.mkdir(parents=True, exist_ok=True)
    Path(a.report).write_text(json.dumps(report, indent=1))
    print(f"ran={r.testsRun} passed={len(r.passed)} failed={len(r.failures)} errors={len(r.errors)} skipped={len(skipped)} "
          f"postgres_passed={report['postgres_tests_passed']} redis_passed={report['redis_tests_passed']}")
    for why, n in Counter(w for _, w in skipped).items():
        print(f"  skipped x{n}: {why}")
    for p in problems:
        print("GATE: " + p)
    return 0 if r.wasSuccessful() and not problems else 1


if __name__ == "__main__":
    sys.exit(main())
