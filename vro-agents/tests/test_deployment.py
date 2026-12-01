"""Guards against the launch path drifting: Dockerfile, Compose, Makefiles, Kubernetes probes and the smoke test must target one application."""
import importlib.util
import re
import shutil
import unittest
from pathlib import Path

import yaml

from tests.helpers import fresh
from tools import smoke
from vro.api import ANY_GATE, AUTHZ, build_app

APP = Path(__file__).resolve().parent.parent
REPO = APP.parent
ENTRYPOINT = "vro.api:create_app"
IN_REPO = (REPO / "docker-compose.yml").exists()


class LaunchPath(unittest.TestCase):
    def test_dockerfile_and_makefile_start_the_same_entrypoint(self):
        self.assertIn(ENTRYPOINT, smoke.docker_command())
        self.assertIn(ENTRYPOINT, (APP / "Makefile").read_text())

    def test_api_reference_lists_every_route(self):
        doc = (APP / "docs/API.md").read_text()
        for r in build_app(fresh()[0]).routes:
            for m in sorted((getattr(r, "methods", None) or set()) - {"HEAD"}):
                self.assertIn(f"| {m} | `{r.path}` |", doc)
        for m, path, _, perms in AUTHZ:                      # and states the permission the code enforces
            row = next(x for x in doc.splitlines() if x.startswith(f"| {m} | `{path}` |"))
            for p in perms if perms != ANY_GATE else ():
                self.assertIn(f"`{p}`", row, row)

    def test_probe_routes_exist(self):
        routes = {r.path for r in build_app(fresh()[0]).routes if hasattr(r, "path")}
        probes = set(re.findall(r"path: (/[a-z]+z)\b", (APP / "infra/k8s/vro.yaml").read_text()))
        probes |= set(re.findall(r"localhost:8000(/\w+)", (APP / "Dockerfile").read_text()))
        if IN_REPO:
            probes |= set(re.findall(r"127\.0\.0\.1:8000(/\w+)", (REPO / "docker-compose.yml").read_text()))
        self.assertTrue(probes)
        self.assertLessEqual(probes, routes)

    @unittest.skipUnless(IN_REPO, "repository root not present (running inside the image)")
    def test_root_compose_builds_the_canonical_app_with_only_importable_services(self):
        services = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
        self.assertEqual(set(services), {"api", "worker", "db", "redis"})
        self.assertEqual(services["api"]["build"]["context"], "./vro-agents")
        self.assertNotIn("command", services["api"])               # the image CMD is what runs
        worker = services["worker"]
        self.assertEqual(worker["image"], services["api"]["image"])
        self.assertTrue(importlib.util.find_spec(worker["command"][2]), "the worker module must exist")
        for name, s in services.items():
            self.assertIn("healthcheck", s, name)

    @unittest.skipUnless(IN_REPO and shutil.which("make"), "repository root or make not available")
    def test_no_second_production_entrypoint_at_the_root(self):
        for name in ("Dockerfile", "src", "requirements.txt"):
            self.assertFalse((REPO / name).exists(), f"{name} belongs under legacy/")
        self.assertNotIn("src.api.main", (REPO / "Makefile").read_text())


if __name__ == "__main__":
    unittest.main()
