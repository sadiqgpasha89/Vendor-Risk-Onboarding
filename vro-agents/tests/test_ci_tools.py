"""The CI gates themselves: they must fail when they should."""
import re
import unittest
from datetime import date
from pathlib import Path

import yaml

from tools.audit import load_exceptions
from tools.run_tests import gate_problems

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
TODAY = date(2026, 12, 1)


class AuditExceptions(unittest.TestCase):
    def test_valid_entry(self):
        self.assertEqual(load_exceptions("# c\nGHSA-x 2027-01-01 alice not reachable here\n", TODAY), ["GHSA-x"])

    def test_expired_too_long_and_incomplete_entries_fail(self):
        for bad in ("GHSA-x 2026-11-30 alice reason", "GHSA-x 2027-12-01 alice reason", "GHSA-x 2027-01-01"):
            with self.assertRaises(ValueError, msg=bad):
                load_exceptions(bad, TODAY)


class ServiceGate(unittest.TestCase):
    ENV = {"VRO_TEST_DATABASE_URL": "x", "VRO_TEST_REDIS_URL": "y"}
    PASSED = ["tests.test_store_pg.PgConformance.test_a", "tests.test_store_pg.PgEndToEnd.test_b", "tests.test_redis.SharedRateLimit.test_c",
              "tests.test_pg_rls.Isolation.test_d", "tests.test_queue_pg.Processes.test_e"]

    def test_clean_run_has_no_problems(self):
        self.assertEqual(gate_problems(self.PASSED, [], self.ENV), [])

    def test_missing_service_missing_tests_or_skips_fail(self):
        self.assertTrue(gate_problems(self.PASSED, [], {}))
        self.assertTrue(gate_problems(self.PASSED[2:], [], self.ENV))
        self.assertTrue(gate_problems(self.PASSED, [("t", "why")], self.ENV))


@unittest.skipUnless((REPO / "docker-compose.yml").exists(), "repository root not present")
class RootWorkflow(unittest.TestCase):
    def test_workflow_is_at_the_root_and_cannot_swallow_failures(self):
        text = WORKFLOW.read_text()
        self.assertNotIn("|| true", text)
        self.assertNotIn("continue-on-error", text)
        self.assertFalse((REPO / "vro-agents" / ".github").exists(), "nested workflows are never run by GitHub")

    def test_aggregate_check_needs_every_job(self):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        self.assertEqual(set(jobs["ci-ok"]["needs"]), set(jobs) - {"ci-ok"})

    def test_third_party_actions_are_pinned_to_commits(self):
        for ref in re.findall(r"uses:\s*([^\s#]+)", WORKFLOW.read_text()):
            self.assertRegex(ref, r"@[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
