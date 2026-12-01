"""Parsers for sanctions / PEP list publications. Pure functions: bytes in, normalised entities out. No network access.

Each parser returns `Parsed`. Entities have {entity_id, name, aliases, type, country, program}. Parsers are strict: a document that does not look
like the expected format raises `ListFormatError`; individual unusable records are counted and make the import fail validation.

Formats (covered by fixture tests only; verify against a current official file before approving a source):
  json                 canonical JSON, for licensed PEP/sanctions providers (and the synthetic demo list)
  ofac_sdn_xml         OFAC SDN.XML
  un_consolidated_xml  UN Security Council consolidated list XML
  eu_fsf_xml           EU Financial Sanctions Files XML (full list)
"""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from xml.parsers import expat


class ListFormatError(ValueError):
    pass


@dataclass
class Parsed:
    entities: list[dict]
    published_at: str | None = None          # ISO date or datetime stated inside the file
    declared_count: int | None = None        # record count stated by the publisher
    skipped: list[str] = field(default_factory=list)
    markers: list[str] = field(default_factory=list)   # free text that may reveal a synthetic list


def _entity(eid: str, name: str, aliases: list[str], etype: str, country: str | None, program: str | None) -> dict:
    seen, out = {name.casefold()}, []
    for a in aliases:
        if a and a.casefold() not in seen:
            seen.add(a.casefold())
            out.append(a)
    return {"entity_id": eid, "name": name, "aliases": out, "type": etype, "country": country, "program": program}


def _join(*parts: str | None) -> str:
    return " ".join(p.strip() for p in parts if p and p.strip())


# ------------------------------------------------------------------------------------------------ canonical JSON
def parse_json(data: bytes) -> Parsed:
    try:
        d = json.loads(data)
        raw = d["entities"]
        assert isinstance(raw, list)
    except (ValueError, KeyError, TypeError, AssertionError) as e:
        raise ListFormatError("expected a JSON object with an 'entities' array") from e
    p = Parsed([], d.get("published_at"), d.get("record_count"), markers=[str(d.get("list_name", "")), str(d.get("source", ""))])
    for i, e in enumerate(raw):
        if not (isinstance(e, dict) and isinstance(e.get("entity_id"), str) and isinstance(e.get("name"), str) and e["name"].strip()
                and e["entity_id"].strip() and isinstance(e.get("aliases", []), list) and all(isinstance(a, str) for a in e.get("aliases", []))):
            p.skipped.append(f"record {i}: needs string entity_id, non-empty name and a list of string aliases")
            continue
        country = e.get("country")
        p.entities.append(_entity(e["entity_id"], e["name"], e.get("aliases", []), str(e.get("type") or "entity"),
                                  country if isinstance(country, str) else None, e.get("program")))
    return p


# ------------------------------------------------------------------------------------------------ XML helpers
def _safe_xml(data: bytes) -> ET.Element:
    """Parse XML refusing any DTD (so no entity expansion or external entities), and strip namespaces."""
    def doctype(*_a):
        raise ListFormatError("XML with a document type declaration is refused")
    probe = expat.ParserCreate()
    probe.StartDoctypeDeclHandler = doctype
    try:
        probe.Parse(data, True)
        root = ET.fromstring(data)
    except (expat.ExpatError, ET.ParseError) as e:
        raise ListFormatError(f"malformed XML: {e}") from e
    for el in root.iter():
        el.tag = el.tag.rsplit("}", 1)[-1]
    return root


def _t(el: ET.Element | None, path: str) -> str:
    return (el.findtext(path) or "").strip() if el is not None else ""


def _date(text: str, fmt: str) -> str | None:
    try:
        return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        return None


# ------------------------------------------------------------------------------------------------ OFAC SDN
def parse_ofac_sdn(data: bytes) -> Parsed:
    root = _safe_xml(data)
    if root.tag != "sdnList":
        raise ListFormatError(f"not an OFAC SDN file (root <{root.tag}>)")
    info = root.find("publshInformation")              # the publisher's spelling
    count = _t(info, "Record_Count")
    p = Parsed([], _date(_t(info, "Publish_Date"), "%m/%d/%Y"), int(count) if count.isdigit() else None)
    for i, e in enumerate(root.findall("sdnEntry")):
        uid, name = _t(e, "uid"), _join(_t(e, "firstName"), _t(e, "lastName"))
        if not uid or not name:
            p.skipped.append(f"sdnEntry {i}: missing uid or name")
            continue
        aliases = [_join(_t(a, "firstName"), _t(a, "lastName")) for a in e.findall("akaList/aka")]
        programs = ",".join(x.text.strip() for x in e.findall("programList/program") if x.text)
        etype = {"individual": "person", "entity": "entity"}.get(_t(e, "sdnType").lower(), _t(e, "sdnType").lower() or "entity")
        # SDN.XML gives country names, not ISO codes: leave country unknown (neutral in scoring) rather than guess.
        p.entities.append(_entity(f"OFAC-{uid}", name, aliases, etype, None, programs or None))
    return p


# ------------------------------------------------------------------------------------------------ UN consolidated
def parse_un_consolidated(data: bytes) -> Parsed:
    root = _safe_xml(data)
    if root.tag != "CONSOLIDATED_LIST":
        raise ListFormatError(f"not a UN consolidated list (root <{root.tag}>)")
    p = Parsed([], root.get("dateGenerated"))
    for path, alias_tag, etype in (("INDIVIDUALS/INDIVIDUAL", "INDIVIDUAL_ALIAS", "person"), ("ENTITIES/ENTITY", "ENTITY_ALIAS", "entity")):
        for i, e in enumerate(root.findall(path)):
            uid = _t(e, "DATAID")
            name = _join(_t(e, "FIRST_NAME"), _t(e, "SECOND_NAME"), _t(e, "THIRD_NAME"), _t(e, "FOURTH_NAME"))
            if not uid or not name:
                p.skipped.append(f"{path} {i}: missing DATAID or name")
                continue
            aliases = [_t(a, "ALIAS_NAME") for a in e.findall(alias_tag)]
            p.entities.append(_entity(f"UN-{uid}", name, aliases, etype, None, _t(e, "UN_LIST_TYPE") or None))
    return p


# ------------------------------------------------------------------------------------------------ EU FSF
def parse_eu_fsf(data: bytes) -> Parsed:
    root = _safe_xml(data)
    if root.tag != "export":
        raise ListFormatError(f"not an EU financial sanctions file (root <{root.tag}>)")
    p = Parsed([], root.get("generationDate"))
    for i, e in enumerate(root.findall("sanctionEntity")):
        uid = e.get("logicalId")
        names = [n.get("wholeName", "").strip() or _join(n.get("firstName"), n.get("middleName"), n.get("lastName")) for n in e.findall("nameAlias")]
        names = [n for n in names if n]
        if not uid or not names:
            p.skipped.append(f"sanctionEntity {i}: missing logicalId or name")
            continue
        st, reg = e.find("subjectType"), e.find("regulation")
        etype = "person" if st is not None and st.get("code") == "person" else "entity"
        p.entities.append(_entity(f"EU-{uid}", names[0], names[1:], etype, None, reg.get("programme") if reg is not None else None))
    return p


ADAPTERS = {"json": parse_json, "ofac_sdn_xml": parse_ofac_sdn, "un_consolidated_xml": parse_un_consolidated, "eu_fsf_xml": parse_eu_fsf}
