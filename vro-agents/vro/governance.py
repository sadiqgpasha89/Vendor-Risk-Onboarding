"""Policy governance: provenance for every rule, immutable versions, recorded sign-off, effective dates and rollback.

In `enforced` mode (always in production and staging) no case is tiered, assessed or approved unless the active policy version was activated
through this process and every one of its rules still has a reviewed, in-date source record. See docs/POLICY_GOVERNANCE.md.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import yaml

from .util import canonical_json, iso, new_id, now, parse_date, sha256_text

# every finding the deterministic specialists can raise (a test keeps this in step with vro/analysis/rules.py)
RULE_IDS = tuple(f"SEC-{i:03d}" for i in range(1, 15)) + tuple(f"FIN-{i:03d}" for i in range(1, 10)) + tuple(f"RES-{i:03d}" for i in range(1, 6)) + (
    "PRV-001", "PRV-002", "PRV-003", "REG-001", "DOC-001", "DOC-002", "ENT-001", "CNC-001", "CON-001", "CON-breach-hours", "CON-liability")
SIGNOFF_CAPACITIES = ("compliance", "legal", "risk_owner")
CLASSES = ("regulatory", "business")


class GovernanceError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def load_snapshot(policy_dir: str, pack: str) -> dict:
    """The complete decision policy of a pack as it is on disk now. Role permissions are access control, not decision policy: excluded."""
    base = Path(policy_dir) / "packs" / pack
    if not (base / "scoring.yaml").is_file():
        raise GovernanceError("E_PACK", f"unknown policy pack {pack!r}")
    gates = yaml.safe_load((base / "gates.yaml").read_text())
    gates.pop("roles", None)
    regions = {}
    for f in sorted((Path(policy_dir) / "packs" / "regions").glob("*.yaml")):
        d = yaml.safe_load(f.read_text())
        regions[d["region"]] = d
    prov = base / "provenance.yaml"
    return {"pack": pack, "scoring": yaml.safe_load((base / "scoring.yaml").read_text()), "gates": gates, "regions": regions,
            "provenance": yaml.safe_load(prov.read_text()) if prov.is_file() else {}}


def version_of(snapshot: dict) -> str:
    plain = _jsonable(snapshot)
    return f"{plain['pack']}@{sha256_text(canonical_json(plain))[:12]}"


def _jsonable(v):
    """YAML gives integer keys and dates; the database and the hash need the same representation both ways."""
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v.isoformat() if isinstance(v, date) else v


def from_stored(snapshot: dict) -> dict:
    """Restore integer keys (tier numbers) that storage turned into strings."""
    def fix(v):
        if isinstance(v, dict):
            return {(int(k) if isinstance(k, str) and k.isdigit() else k): fix(x) for k, x in v.items()}
        return [fix(x) for x in v] if isinstance(v, list) else v
    return fix(snapshot)


def inventory(snapshot: dict) -> list[str]:
    """Every item of a policy that needs its own provenance record."""
    s, g = snapshot["scoring"], snapshot["gates"]
    items = [f"scoring.{k}" for k in s if k not in ("scoring_version", "floors", "unknowns")]
    items += [f"scoring.floors.{k}" for k in s.get("floors", {})] + [f"scoring.unknowns.{k}" for k in s.get("unknowns", {})]
    items += [f"gates.evidence_matrix.T{t}" for t in g.get("evidence_matrix", {})]
    items += [f"gates.{k}" for k in g if k != "evidence_matrix"]
    for region, r in snapshot["regions"].items():
        for key, value in r.items():
            if key in ("region", "regulation_refs"):
                continue
            if key == "required_clauses":
                items += [f"region.{region}.clause.{c}" for c in value]
            elif key == "additional_evidence":
                items += [f"region.{region}.evidence.{d}" for docs in value.values() for d in docs]
            else:
                items.append(f"region.{region}.{key}")
    return sorted(set(items) | {f"rule.{r}" for r in RULE_IDS})


def provenance_problems(snapshot: dict, today: date) -> list[str]:
    prov = snapshot.get("provenance") or {}
    records, problems = prov.get("items") or {}, []
    if not str(prov.get("owner") or "").strip():
        problems.append("the pack has no accountable owner")
    for item in inventory(snapshot):
        r = records.get(item)
        if not r:
            problems.append(f"{item}: no provenance record")
            continue
        missing = [k for k in ("owner", "reviewed_by", "applicability") if not str(r.get(k) or "").strip()]
        if r.get("status") != "reviewed":
            missing.insert(0, "not reviewed")
        if r.get("class") not in CLASSES:
            missing.append("class (regulatory or business)")
        if r.get("class") == "regulatory":
            src = r.get("source") or {}
            missing += [f"source.{k}" for k in ("instrument", "section") if not str(src.get(k) or "").strip()]
        effective, review_due = parse_date(str(r.get("effective_date") or "")), parse_date(str(r.get("review_due") or ""))
        if not effective:
            missing.append("effective_date")
        elif effective > today:
            missing.append(f"not effective until {effective}")
        if not review_due:
            missing.append("review_due")
        elif review_due < today:
            missing.append(f"review overdue since {review_due}")
        if missing:
            problems.append(f"{item}: {', '.join(missing)}")
    return problems


class Governance:
    """Storage of versions, sign-offs and activations. All three tables are append-only."""

    def __init__(self, store):
        self.store = store

    def record_version(self, snapshot: dict, by: str) -> str:
        version = version_of(snapshot)
        self.store.execute("INSERT INTO policy_versions(version,pack,snapshot,created_by,created_at) VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
                           (version, snapshot["pack"], canonical_json(_jsonable(snapshot)), by, iso(now())))
        return version

    def snapshot(self, version: str) -> dict | None:
        row = self.store.one("SELECT snapshot FROM policy_versions WHERE version=?", (version,))
        return None if not row else from_stored(row["snapshot"])

    def signoffs(self, version: str) -> list[dict]:
        return self.store.query("SELECT * FROM policy_signoffs WHERE version=? ORDER BY signed_at", (version,))

    def sign(self, version: str, capacity: str, user: str, tenant: str, rationale: str, benchmark_sha: str | None) -> str:
        if capacity not in SIGNOFF_CAPACITIES:
            raise GovernanceError("E_CAPACITY", f"capacity must be one of {', '.join(SIGNOFF_CAPACITIES)}")
        if len((rationale or "").strip()) < 15:
            raise GovernanceError("E_RATIONALE", "a sign-off needs a substantive written rationale")
        if not self.snapshot(version):
            raise GovernanceError("E_VERSION", "unknown policy version")
        if any(s["user_id"] == user or s["capacity"] == capacity for s in self.signoffs(version)):
            raise GovernanceError("E_4EYES", "each capacity signs once, and each person signs in one capacity only")
        sid = new_id("ps_")
        self.store.insert("policy_signoffs", {"signoff_id": sid, "version": version, "capacity": capacity, "user_id": user, "user_tenant": tenant,
                                              "rationale": rationale.strip(), "benchmark_sha": benchmark_sha, "signed_at": iso(now())})
        return sid

    def signoff_problems(self, version: str, excluded_users: tuple[str, ...] = ()) -> list[str]:
        signed = {s["capacity"]: s["user_id"] for s in self.signoffs(version)}
        p = [f"missing {c} sign-off" for c in SIGNOFF_CAPACITIES if c not in signed]
        p += [f"the {c} sign-off is by the requester or approver of this activation" for c, u in signed.items() if u in excluded_users]
        return p

    def activate(self, version: str, effective_from: str, by: str, activation_id: str, kind: str) -> None:
        with self.store.advisory_lock("policy:activation"):
            seq = int(self.store.one("SELECT COALESCE(MAX(seq),0)+1 n FROM policy_activation_log")["n"])
            self.store.insert("policy_activation_log", {"seq": seq, "version": version, "effective_from": effective_from, "activated_by": by,
                                                        "activated_at": iso(now()), "activation_id": activation_id, "kind": kind})

    def active(self) -> dict | None:
        """The activation in force now: the latest one whose effective date has arrived."""
        return self.store.one("SELECT * FROM policy_activation_log WHERE effective_from<=? ORDER BY effective_from DESC, seq DESC LIMIT 1", (iso(now()),))

    def was_activated(self, version: str) -> bool:
        return bool(self.store.one("SELECT 1 x FROM policy_activation_log WHERE version=?", (version,)))

    def history(self, limit: int = 50) -> list[dict]:
        return self.store.query("SELECT * FROM policy_activation_log ORDER BY seq DESC LIMIT ?", (limit,))
