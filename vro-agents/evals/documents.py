"""Extraction quality on the synthetic gold corpus: `python -m evals.documents [--require-ocr] [--json report.json]`.

Fails when a metric is below evals/thresholds_documents.yaml or any document is routed differently from its label.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections import defaultdict
from pathlib import Path

import yaml

from tools.doccorpus import Item, build
from vro.docproc import process
from vro.quotes import locate_quote

HERE = Path(__file__).resolve().parent


def _tokens(text: str) -> list[str]:
    return re.findall(r"[\w'%.,-]*\w", text.casefold())


def _squash(text: str) -> str:
    return " ".join(_tokens(text))


def completeness(gold: list[str], got: str) -> float:
    have = defaultdict(int)
    for t in _tokens(got):
        have[t] += 1
    want = [t for line in gold for t in _tokens(line)]
    found = 0
    for t in want:
        if have[t]:
            have[t] -= 1
            found += 1
    return found / len(want) if want else 1.0


def reading_order(gold: list[str], got: str) -> float:
    """Share of consecutive gold lines that appear in the extraction in that order (a lost line counts as out of order)."""
    flat = _squash(got)
    positions = [flat.find(_squash(line)) for line in gold]
    pairs = list(zip(positions, positions[1:]))
    return sum(a >= 0 and b > a for a, b in pairs) / len(pairs) if pairs else 1.0


def evaluate(item: Item) -> dict:
    ocr_confidence: list[float] = []
    d = process(item.data, item.name + ".pdf", pdf_cfg={"langs": item.langs})
    status = "NEEDS_REVIEW" if d.status == "ACCEPTED" and d.review_reasons else d.status
    r = {"name": item.name, "category": item.category, "features": list(item.features), "expected": item.expect, "status": status,
         "reasons": d.review_reasons or ([d.reason] if d.reason else []), "routing_ok": status == item.expect, "pages": []}
    ocr_confidence = [p["confidence"] for p in d.parse_meta.get("ocr_pages_detail", []) if p.get("confidence") is not None]
    r["ocr_confidence"] = round(sum(ocr_confidence) / len(ocr_confidence), 1) if ocr_confidence else None
    if item.expect in ("REJECTED", "UNSUPPORTED_PARSER") or not item.pages:
        return r
    pages = d.clean_pages
    for n, gold in enumerate(item.pages, 1):
        got = pages[n - 1] if n <= len(pages) else ""
        r["pages"].append({"page": n, "completeness": round(completeness(gold, got), 4), "reading_order": round(reading_order(gold, got), 4)})
    if item.quotes:
        r["quote_location"] = round(sum(locate_quote(pages, q, 0.9)[1] == n for q, n in item.quotes) / len(item.quotes), 4)
    if item.rows:
        r["table_rows"] = round(sum(any(_squash(" ".join(cells)) in _squash(line) for line in pages[n - 1].split("\n")) for n, cells in item.rows) / len(item.rows), 4)
    if item.category != "any":
        r["classified"] = d.doc_type == item.category
    return r


def aggregate(results: list[dict]) -> dict:
    def mean(values):
        values = list(values)
        return round(sum(values) / len(values), 4) if values else None
    text_pages = [p for r in results if "scan" not in r["features"] and "noisy_scan" not in r["features"] for p in r["pages"]]
    ocr = [r for r in results if "scan" in r["features"] and r["pages"]]
    return {
        "routing_accuracy": mean(float(r["routing_ok"]) for r in results),
        "text_completeness_min": min((p["completeness"] for p in text_pages), default=None),
        "text_reading_order_min": min((p["reading_order"] for p in text_pages), default=None),
        "ocr_completeness_min": min((p["completeness"] for r in ocr for p in r["pages"]), default=None),
        "ocr_confidence_min": min((r["ocr_confidence"] for r in ocr if r["ocr_confidence"] is not None), default=None),
        "quote_location": mean(r["quote_location"] for r in results if "quote_location" in r),
        "table_rows": mean(r["table_rows"] for r in results if "table_rows" in r),
        "classification": mean(float(r["classified"]) for r in results if "classified" in r),
        "languages_exercised": sorted({"deu" if "german" in r["name"] else "fra" if "french" in r["name"] else "eng" for r in results}),
    }


def run(require_ocr: bool = False) -> dict:
    ocr = bool(shutil.which("tesseract") and shutil.which("pdftoppm"))
    results = [evaluate(i) for i in build(include_ocr=ocr)]
    metrics = aggregate(results)
    thresholds = yaml.safe_load((HERE / "thresholds_documents.yaml").read_text())
    failures = [f"{r['name']}: expected {r['expected']}, got {r['status']} ({'; '.join(r['reasons'])})" for r in results if not r["routing_ok"]]
    for name, minimum in thresholds.items():
        if name.startswith("ocr_") and not ocr:
            continue
        value = metrics.get(name)
        if value is None or value < minimum:
            failures.append(f"{name} = {value}, required >= {minimum}")
    if require_ocr and not ocr:
        failures.append("tesseract and poppler are required but not installed")
    return {"passed": not failures, "corpus": "synthetic", "ocr_run": ocr, "failures": failures, "metrics": metrics, "documents": results}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--require-ocr", action="store_true")
    ap.add_argument("--json", default=str(HERE / "documents_report.json"))
    a = ap.parse_args(argv)
    report = run(a.require_ocr)
    Path(a.json).write_text(json.dumps(report, indent=1))
    print(json.dumps({k: report[k] for k in ("passed", "ocr_run", "failures", "metrics")}, indent=1))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
