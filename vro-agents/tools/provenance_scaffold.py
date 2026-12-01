"""Add an UNREVIEWED provenance stub for every policy item that lacks one: python -m tools.provenance_scaffold [pack]

It never fills in sources, owners or dates: those are for the accountable reviewers.
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

from vro.governance import inventory, load_snapshot

ROOT = Path(__file__).resolve().parent.parent
HEADER = """# Provenance of every decision rule in this pack (docs/POLICY_GOVERNANCE.md).
# NOTHING HERE IS REVIEWED. These are empty stubs: production refuses decisions until the accountable people complete them.
# Per item: class (regulatory | business), owner, applicability, effective_date, review_due, reviewed_by, status: reviewed,
# and for regulatory items source: {instrument, section, url}. Verify every reference against the authoritative text.
"""


def main(argv=None) -> int:
    pack = (argv or sys.argv[1:] or ["default"])[0]
    snap = load_snapshot(str(ROOT / "policy"), pack)
    prov = snap["provenance"] or {"owner": "", "items": {}}
    for item in inventory(snap):
        prov["items"].setdefault(item, {"class": "", "owner": "", "applicability": "", "effective_date": "", "review_due": "", "reviewed_by": "",
                                        "status": "unreviewed"})
    body = "owner: " + yaml.safe_dump(prov.get("owner") or "", default_style='"').strip().split("\n")[0] + "\nitems:\n"
    for item in sorted(prov["items"]):
        body += f"  {item}: {yaml.safe_dump(prov['items'][item], default_flow_style=True, sort_keys=False, width=1000).strip()}\n"
    (ROOT / "policy" / "packs" / pack / "provenance.yaml").write_text(HEADER + body)
    print(f"{len(prov['items'])} records in policy/packs/{pack}/provenance.yaml")
    return 0


if __name__ == "__main__":
    sys.exit(main())
