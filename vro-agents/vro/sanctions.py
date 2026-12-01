"""Shared, persisted sanctions / PEP list versions with fail-closed health checks.

* The database is the only source of truth: every screening reads the ACTIVE version of each required source, so all replicas agree and a
  restart changes nothing. Parsed indexes are cached per immutable version id.
* An import is staged, validated, then activated atomically (previous ACTIVE -> SUPERSEDED in the same transaction). Failures are persisted.
* A required source that is missing, empty, synthetic (outside the demo profile), stale, tampered with or has an unresolved failed refresh
  BLOCKS screening and approval until an authorised human resolves it.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from .config import ROOT, is_production
from .sanctions_sources import ADAPTERS, ListFormatError
from .screening import SanctionsList
from .util import canonical_json, iso, new_id, now, sha256_text

DEMO_SOURCE = "synthetic_demo"
META = ("version_id", "source_id", "list_name", "status", "kind", "jurisdiction", "licence_basis", "synthetic", "dataset_version", "published_at",
        "effective_at", "retrieved_at", "checksum", "entity_checksum", "signed_by", "entity_count", "parser_result", "created_by", "created_at",
        "activated_at", "activated_by", "resolved_by", "resolution", "seq")
_COLS = ",".join(META)


class ScreeningBlocked(Exception):
    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__("screening is blocked: " + "; ".join(reasons))


class ListRejected(ValueError):
    """An import or activation request that cannot be accepted. `version_id` is set when the attempt was persisted."""
    def __init__(self, message: str, version_id: str | None = None):
        self.version_id = version_id
        super().__init__(message)


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=now().tzinfo)


def _looks_synthetic(entities: list[dict], markers: list[str]) -> bool:
    return (any("synthetic" in (m or "").lower() for m in markers)
            or any(e["entity_id"].upper().startswith("SYN-") or str(e.get("program") or "").upper().startswith("SYN-") for e in entities))


class SanctionsRegistry:
    def __init__(self, store, settings):
        self.store, self.settings = store, settings
        path = Path(settings.sanctions_config or Path(settings.policy_dir) / "sanctions_sources.yaml")
        cfg = yaml.safe_load(path.read_text())
        self.sources: dict[str, dict] = cfg["sources"]
        self.profile = "approved" if is_production(settings.app_env) else settings.sanctions_profile
        if self.profile not in ("demo", "approved"):
            raise ValueError(f"VRO_SANCTIONS_PROFILE must be demo or approved, not {self.profile!r}")
        for sid, s in self.sources.items():
            if s.get("adapter") not in ADAPTERS:
                raise ValueError(f"sanctions source {sid}: unknown adapter {s.get('adapter')!r}")
        self._cache: dict[str, SanctionsList] = {}
        if self.profile == "demo":
            self._bootstrap_demo()

    # ------------------------------------------------------------------ configuration
    def required(self) -> list[str]:
        if self.profile == "demo":
            return [DEMO_SOURCE]
        return sorted(s for s, c in self.sources.items() if c.get("approved") and not c.get("synthetic"))

    def configuration_problems(self) -> list[str]:
        if self.profile == "demo":
            return []
        req = self.required()
        out = [] if req else ["no sanctions source is approved for this deployment (set approved: true and licence_basis in the sources file)"]
        out += [f"sanctions source {s}: licence_basis is empty" for s in req if not str(self.sources[s].get("licence_basis") or "").strip()]
        if not any(self.sources[s].get("kind", "sanctions") == "sanctions" for s in req) and req:
            out.append("no approved source of kind 'sanctions'")
        return out

    def _source(self, source_id: str) -> dict:
        s = self.sources.get(source_id)
        if not s:
            raise ListRejected(f"unknown sanctions source {source_id!r}")
        if self.profile == "approved" and s.get("synthetic"):
            raise ListRejected(f"source {source_id} is synthetic and cannot be used outside the demo profile")
        if self.profile == "approved" and not s.get("approved"):
            raise ListRejected(f"source {source_id} is not approved for this deployment")
        return s

    def _bootstrap_demo(self) -> None:
        """Demo/test only: load the generated synthetic list once into an empty database."""
        p = ROOT / "data" / "synth" / "sanctions_list.json"
        if DEMO_SOURCE in self.sources and p.is_file() and not self.store.one("SELECT 1 x FROM sanctions_versions WHERE source_id=?", (DEMO_SOURCE,)):
            self.import_list(DEMO_SOURCE, p.read_bytes(), dataset_version="generated", published_at=iso(now()), by="system:demo-bootstrap")

    # ------------------------------------------------------------------ reads
    def versions(self, source_id: str, limit: int = 20) -> list[dict]:
        return self.store.query(f"SELECT {_COLS} FROM sanctions_versions WHERE source_id=? ORDER BY seq DESC LIMIT ?", (source_id, limit))

    def active(self, source_id: str) -> dict | None:
        return self.store.one(f"SELECT {_COLS} FROM sanctions_versions WHERE source_id=? AND status='ACTIVE'", (source_id,))

    def version(self, version_id: str) -> dict | None:
        return self.store.one(f"SELECT {_COLS} FROM sanctions_versions WHERE version_id=?", (version_id,))

    def _index(self, row: dict) -> SanctionsList:
        vid = row["version_id"]
        if vid not in self._cache:
            full = self.store.one("SELECT entities FROM sanctions_versions WHERE version_id=?", (vid,))
            entities = full["entities"]
            if sha256_text(canonical_json(entities)) != row["entity_checksum"]:
                raise ScreeningBlocked([f"{row['source_id']}: invalid (stored entities do not match their checksum)"])
            sl = SanctionsList(row["list_name"], entities, row["source_id"])
            sl.source_id, sl.version_id = row["source_id"], vid
            sl.entity_hashes = {e["entity_id"]: sha256_text(canonical_json(e))[:16] for e in entities}
            while len(self._cache) >= 8:                      # old versions are only needed briefly
                self._cache.pop(next(iter(self._cache)))
            self._cache[vid] = sl
        return self._cache[vid]

    def source_health(self, source_id: str) -> dict:
        cfg, row, reasons = self.sources.get(source_id) or {}, self.active(source_id), []
        if not row:
            reasons.append("missing (no active version)")
        else:
            if not row["entity_count"]:
                reasons.append("empty")
            elif row["entity_count"] < int(cfg.get("min_entries", 1)):
                reasons.append(f"incomplete ({row['entity_count']} entries, minimum {cfg.get('min_entries')})")
            if row["synthetic"] and self.profile != "demo":
                reasons.append("synthetic list outside the demo profile")
            retrieved = _parse_ts(row["retrieved_at"])
            if not retrieved or now() - retrieved > timedelta(days=float(cfg.get("max_age_days", 1))):
                reasons.append(f"stale (not refreshed within {cfg.get('max_age_days', 1)} days)")
            published = _parse_ts(row["published_at"])
            limit = cfg.get("max_publication_age_days")
            if limit and (not published or now() - published > timedelta(days=float(limit))):
                reasons.append(f"expired (publication older than {limit} days)")
            try:
                self._index(row)
            except ScreeningBlocked:
                reasons.append("invalid (checksum mismatch)")
        # newest attempt that failed, was refused or is held, and that nobody has resolved, after the active version was last confirmed
        bad = self.store.one(f"SELECT {_COLS} FROM sanctions_versions WHERE source_id=? AND status IN ('REJECTED','FAILED','HELD') AND resolved_by IS NULL "
                             "ORDER BY seq DESC LIMIT 1", (source_id,))
        if bad and (not row or bad["seq"] > row["seq"]):
            reasons.append(f"failed refresh ({bad['status']} {bad['version_id']}) awaiting resolution by an administrator")
        return {"source_id": source_id, "ok": not reasons, "reasons": reasons, "active": row,
                "jurisdiction": cfg.get("jurisdiction"), "licence_basis": cfg.get("licence_basis")}

    def health(self) -> dict:
        problems = self.configuration_problems()
        sources = [self.source_health(s) for s in self.required()]
        problems += [f"{h['source_id']}: {r}" for h in sources for r in h["reasons"]]
        if not sources and not problems:
            problems.append("no sanctions source is required: nothing would be screened")
        return {"profile": self.profile, "ok": not problems, "reasons": problems, "sources": sources}

    def lists(self) -> list[SanctionsList]:
        """The lists to screen against, or ScreeningBlocked. Never returns an empty or partial set."""
        h = self.health()
        if not h["ok"]:
            raise ScreeningBlocked(h["reasons"])
        return [self._index(s["active"]) for s in h["sources"]]

    def current_versions(self) -> dict[str, str]:
        """{source_id: 'version_id@activated_at'}: changes whenever a different activation is in force (including rollback)."""
        out = {}
        for s in self.required():
            r = self.active(s)
            if r:
                out[s] = f"{r['version_id']}@{r['activated_at']}"
        return out

    # ------------------------------------------------------------------ writes
    def _next_seq(self) -> int:
        return int(self.store.one("SELECT COALESCE(MAX(seq),0)+1 n FROM sanctions_versions")["n"])

    def _record(self, row: dict) -> None:
        with self.store.advisory_lock("sanctions:seq"):
            self.store.insert("sanctions_versions", {**row, "seq": self._next_seq()})

    def import_list(self, source_id: str, data: bytes, *, dataset_version: str, published_at: str | None = None, effective_at: str | None = None,
                    checksum: str | None = None, signed_by: str | None = None, by: str) -> dict:
        """Stage -> validate -> activate. Returns {version_id, status, changed}. Raises ListRejected (the failed attempt is persisted)."""
        cfg = self._source(source_id)
        digest = hashlib.sha256(data).hexdigest()
        with self.store.advisory_lock(f"sanctions:{source_id}"):
            current = self.active(source_id)
            base = {"version_id": new_id("sl_"), "source_id": source_id, "list_name": cfg["list_name"], "kind": cfg.get("kind", "sanctions"),
                    "jurisdiction": cfg.get("jurisdiction"), "licence_basis": cfg.get("licence_basis"), "synthetic": int(bool(cfg.get("synthetic"))),
                    "dataset_version": dataset_version, "published_at": published_at, "effective_at": effective_at, "retrieved_at": iso(now()),
                    "checksum": digest, "signed_by": signed_by, "created_by": by, "created_at": iso(now())}
            errors: list[str] = []
            parsed = None
            if checksum and checksum.lower() != digest:
                errors.append("checksum does not match the content")
            else:
                try:
                    parsed = ADAPTERS[cfg["adapter"]](data)
                except ListFormatError as e:
                    errors.append(str(e))
                except Exception as e:  # noqa: BLE001 - any parser crash must be recorded as a failed refresh
                    errors.append(f"parser failed: {type(e).__name__}")
            entities = sorted(parsed.entities, key=lambda e: e["entity_id"]) if parsed else []
            result: dict = {"adapter": cfg["adapter"], "parsed": len(entities)}
            if parsed:
                base["published_at"] = published_at = parsed.published_at or published_at
                if parsed.skipped:
                    errors.append(f"{len(parsed.skipped)} unusable record(s)")
                    result["skipped"] = parsed.skipped[:20]
                if not entities:
                    errors.append("list is empty")
                if len({e["entity_id"] for e in entities}) != len(entities):
                    errors.append("duplicate entity ids")
                if parsed.declared_count is not None and parsed.declared_count != len(entities) + len(parsed.skipped):
                    errors.append(f"publisher declares {parsed.declared_count} records, file has {len(entities) + len(parsed.skipped)}")
                if entities and len(entities) < int(cfg.get("min_entries", 1)):
                    errors.append(f"only {len(entities)} entries; minimum for this source is {cfg.get('min_entries')}")
                synthetic = _looks_synthetic(entities, parsed.markers)
                base["synthetic"] = int(synthetic or bool(cfg.get("synthetic")))
                if synthetic and self.profile != "demo":
                    errors.append("content is synthetic; it cannot be used outside the demo profile")
                if _parse_ts(published_at) is None:
                    errors.append("publication date is missing or invalid")
                elif _parse_ts(published_at) > now() + timedelta(days=1):
                    errors.append("publication date is in the future")
                elif current and _parse_ts(current["published_at"]) and _parse_ts(published_at) < _parse_ts(current["published_at"]):
                    errors.append("older than the active version (use an explicit rollback instead)")
            base.update(entity_count=len(entities), entities=entities, entity_checksum=sha256_text(canonical_json(entities)))
            if errors:
                self._record({**base, "status": "REJECTED" if parsed else "FAILED", "entities": [], "parser_result": {**result, "errors": errors}})
                self.store.audit(None, by, "system", "SANCTIONS_IMPORT_FAILED", "list", source_id, {"version_id": base["version_id"], "errors": errors})
                raise ListRejected("; ".join(errors), base["version_id"])
            if current and current["entity_checksum"] == base["entity_checksum"]:
                # same content confirmed again: refresh freshness; this also resolves earlier failed attempts
                self.store.update("sanctions_versions", "version_id", current["version_id"],
                                  {"retrieved_at": base["retrieved_at"], "published_at": published_at, "dataset_version": dataset_version,
                                   "checksum": digest, "signed_by": signed_by, "seq": self._next_seq()})
                self.store.audit(None, by, "system", "SANCTIONS_LIST_REFRESHED", "list", source_id, {"version_id": current["version_id"]})
                return {"version_id": current["version_id"], "status": "ACTIVE", "changed": False}
            if current:
                old = {e["entity_id"] for e in self.store.one("SELECT entities FROM sanctions_versions WHERE version_id=?", (current["version_id"],))["entities"]}
                new = {e["entity_id"] for e in entities}
                result.update(added=len(new - old), delisted=len(old - new), delisted_ids=sorted(old - new)[:100])
                shrink = 100.0 * len(old - new) / max(1, len(old))
                if shrink > float(cfg.get("max_delisted_pct", 10)):
                    msg = f"{shrink:.1f}% of active entries would be delisted (limit {cfg.get('max_delisted_pct', 10)}%)"
                    self._record({**base, "status": "HELD", "parser_result": {**result, "errors": [msg]}})
                    self.store.audit(None, by, "system", "SANCTIONS_IMPORT_HELD", "list", source_id, {"version_id": base["version_id"], "reason": msg})
                    raise ListRejected(msg + "; held for an administrator", base["version_id"])
            self._record({**base, "status": "STAGED", "parser_result": result})
            self._activate(source_id, base["version_id"], by)
            return {"version_id": base["version_id"], "status": "ACTIVE", "changed": True}

    def _activate(self, source_id: str, version_id: str, by: str, resolution: str | None = None) -> None:
        with self.store.tx():
            self.store.execute("UPDATE sanctions_versions SET status='SUPERSEDED' WHERE source_id=? AND status='ACTIVE'", (source_id,))
            changes = {"status": "ACTIVE", "activated_at": iso(now()), "activated_by": by, "seq": self._next_seq()}
            if resolution:
                changes.update(resolved_by=by, resolution=resolution)
            self.store.update("sanctions_versions", "version_id", version_id, changes)
        row = self.version(version_id)
        self.store.audit(None, by, "human" if resolution else "system", "SANCTIONS_LIST_ACTIVATED", "list", source_id,
                         {k: row[k] for k in ("version_id", "list_name", "dataset_version", "published_at", "checksum", "entity_count", "signed_by")}
                         | {"resolution": resolution})

    def activate(self, version_id: str, *, by: str, rationale: str) -> dict:
        """Human decision: roll back to an earlier validated version, or accept a held one. Freshness checks still apply afterwards."""
        if len((rationale or "").strip()) < 10:
            raise ListRejected("a written rationale (10+ characters) is required")
        row = self.version(version_id)
        if not row:
            raise ListRejected("unknown version")
        self._source(row["source_id"])
        if row["status"] not in ("SUPERSEDED", "HELD", "STAGED"):
            raise ListRejected(f"a {row['status']} version cannot be activated")
        with self.store.advisory_lock(f"sanctions:{row['source_id']}"):
            self._activate(row["source_id"], version_id, by, rationale.strip())
        return self.version(version_id)

    def resolve_failure(self, version_id: str, *, by: str, rationale: str) -> dict:
        """Human decision to keep using the active version despite a failed/held refresh. Does not override staleness."""
        if len((rationale or "").strip()) < 10:
            raise ListRejected("a written rationale (10+ characters) is required")
        row = self.version(version_id)
        if not row or row["status"] not in ("REJECTED", "FAILED", "HELD") or row["resolved_by"]:
            raise ListRejected("no unresolved failed or held attempt with that id")
        # resolving one attempt resolves the earlier failures of the same source too
        self.store.execute("UPDATE sanctions_versions SET resolved_by=?, resolution=? WHERE source_id=? AND status IN ('REJECTED','FAILED','HELD') "
                           "AND resolved_by IS NULL AND seq<=?", (by, rationale.strip(), row["source_id"], row["seq"]))
        self.store.audit(None, by, "human", "SANCTIONS_FAILURE_RESOLVED", "list", row["source_id"], {"version_id": version_id, "rationale": rationale})
        return self.version(version_id)
