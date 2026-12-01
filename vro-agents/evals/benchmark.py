"""Policy benchmark: how the active rules treat labelled cases, per tier, jurisdiction and domain.

    python -m evals.benchmark [--file evals/benchmark_synthetic.yaml] [--json out.json]

A benchmark may support a production sign-off only if it declares `kind: reviewed`, `independent: true` and a reviewer. The bundled file is
SYNTHETIC and author-labelled: it is regression evidence, never regulatory validation.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import yaml

from vro.agents.services import Services
from vro.config import Settings
from vro.screening import SanctionsList
from vro.util import sha256_bytes
from vro.workflow import Workflow

from .harness import drive

HERE = Path(__file__).resolve().parent


class _NoMatchLists:
    """Screening is evaluated separately; the benchmark measures tiering and findings, so it screens against one irrelevant entry."""
    def lists(self):
        return [SanctionsList("BENCHMARK_PLACEHOLDER", [{"entity_id": "B-0", "name": "Zzyzx Placeholder Entity", "aliases": []}], "benchmark")]

    def current_versions(self):
        return {"benchmark": "1"}

    def health(self):
        return {"ok": True, "reasons": []}


def _domain(rule: str) -> str:
    return rule.split("-")[0]


def _score(pairs: list[tuple[bool, bool]]) -> dict:
    tp = sum(e and g for e, g in pairs)
    fp = sum(g and not e for e, g in pairs)
    fn = sum(e and not g for e, g in pairs)
    return {"tp": tp, "false_positives": fp, "false_negatives": fn, "precision": round(tp / (tp + fp), 4) if tp + fp else None,
            "recall": round(tp / (tp + fn), 4) if tp + fn else None}


def run(path: str | Path, snapshot: dict | None = None) -> dict:
    path = Path(path)
    raw = path.read_bytes()
    spec = yaml.safe_load(raw)
    results = []
    for case in spec["cases"]:
        svc = Services(Settings(db_path=":memory:", llm_provider="rules", app_env="test", policy_governance="demo", job_embedded_workers=0),
                       sanctions=_NoMatchLists())
        if snapshot:
            svc.policy.load(snapshot)
            svc.reset_scoring()
        base = path.parent / case["dir"]
        intake = json.loads((base / "intake.json").read_text())
        docs = {p.name: p.read_bytes() for p in sorted((base / "docs").glob("*")) if p.is_file()}
        r = drive(svc, Workflow(svc), case["id"], finish=False, loaded=(intake, {}, docs))
        results.append({"id": case["id"], "jurisdictions": intake["jurisdictions"], "expected_tier": case["expected_tier"], "tier": r["final_tier"],
                        "expected_rules": sorted(case.get("expected_rules", [])), "absent_rules": sorted(case.get("absent_rules", [])), "rules": r["rules"]})
    tiers = {t: _score([(c["expected_tier"] == t, c["tier"] == t) for c in results]) for t in (1, 2, 3, 4)}
    domains, regions = defaultdict(list), defaultdict(list)
    for c in results:
        for rule in set(c["expected_rules"]) | set(c["absent_rules"]):       # only rules the labeller judged for this case
            pair = (rule in c["expected_rules"], rule in c["rules"])
            domains[_domain(rule)].append(pair)
            for j in c["jurisdictions"]:
                regions[j].append(pair)
    report = {"benchmark": path.name, "sha256": sha256_bytes(raw), "kind": spec.get("kind"), "independent": bool(spec.get("independent")),
              "reviewed_by": spec.get("reviewed_by") or "", "cases": len(results),
              "tier_accuracy": round(sum(c["tier"] == c["expected_tier"] for c in results) / len(results), 4), "by_tier": tiers,
              "by_domain": {k: _score(v) for k, v in sorted(domains.items())},
              "by_jurisdiction": {k: {**_score(v), "tier_accuracy": round(sum(c["tier"] == c["expected_tier"] for c in results if k in c["jurisdictions"])
                                                                          / sum(k in c["jurisdictions"] for c in results), 4)} for k, v in sorted(regions.items())},
              "detail": results}
    t = spec["thresholds"]
    failures = [] if report["tier_accuracy"] >= t["tier_accuracy"] else [f"tier accuracy {report['tier_accuracy']} < {t['tier_accuracy']}"]
    for group in ("by_domain", "by_jurisdiction"):
        for key, m in report[group].items():
            for metric in ("precision", "recall"):
                if m[metric] is not None and m[metric] < t[metric]:
                    failures.append(f"{group} {key} {metric} {m[metric]} < {t[metric]}")
    report.update(failures=failures, passed=not failures)
    report["supports_signoff"] = report["passed"] and report["kind"] == "reviewed" and report["independent"] and bool(report["reviewed_by"])
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--file", default=str(HERE / "benchmark_synthetic.yaml"))
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    rep = run(a.file)
    if a.json:
        Path(a.json).write_text(json.dumps(rep, indent=1))
    print(json.dumps({k: v for k, v in rep.items() if k != "detail"}, indent=1))
    return 0 if rep["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
