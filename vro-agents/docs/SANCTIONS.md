# Sanctions and PEP screening

**Screening is not legal clearance.** It is a recall-first name match that proposes candidates. Only an authorised human (role `aml`) can clear
or confirm a match, and a clean screening result does not mean a party is permissible to deal with. It does not cover every regime, ownership
you have not declared, or non-Latin-script names reliably.

## Supported sources

| Source id | Adapter | Jurisdiction | Notes |
|---|---|---|---|
| `ofac_sdn` | OFAC SDN XML | US | SDN list only (not the consolidated non-SDN lists). Country is not extracted |
| `un_consolidated` | UN consolidated XML | UN | Individuals and entities |
| `eu_fsf` | EU Financial Sanctions Files XML | EU | Name aliases and programme |
| `pep_licensed` | canonical JSON | as licensed | Convert your provider's export; check the licence permits this use |
| `synthetic_demo` | canonical JSON | none | Fictional. Demo profile only |

India, the UK and other national lists have **no adapter**. If you must screen against them, add an adapter or a licensed JSON feed first.
The three XML adapters are tested against small fictional fixtures only: **verify each one against a current official file** and set realistic
`min_entries` values before approving a source.

Canonical JSON: `{"list_name": "...", "published_at": "<ISO 8601>", "record_count": 2, "entities": [{"entity_id": "p-1", "name": "...",
"aliases": [], "type": "person|entity", "country": "DE", "program": "..."}]}`.

## Profiles

* `demo` (default only for `APP_ENV=local|test|dev`): screens against the generated synthetic list.
* `approved` (always in production and staging): every source with `approved: true` and a non-empty `licence_basis` in the sources file is
  required. Synthetic sources and synthetic-looking content are refused at import, at start-up and at screening time.

Copy `policy/sanctions_sources.yaml`, edit it with Compliance and set `VRO_SANCTIONS_CONFIG`.

## Loading and updating

The application does not download lists. Fetch them with your approved process, then:

```bash
python -m vro.cli sanctions import ofac_sdn sdn.xml --dataset-version 2026-12-01 --checksum <sha256> --user <your id>
python -m vro.cli sanctions status
```

or post to `POST /v1/webhooks/sanctions-list-updated` with
`{"source_id", "dataset_version", "checksum", "content_base64", "published_at"?, "effective_at"?}`, signed with
`WEBHOOK_SECRET_SANCTIONS_<SOURCE_ID>` (`x-timestamp`, `x-nonce`, `x-signature` = HMAC-SHA256 of `timestamp.nonce.body`). Production accepts
only per-source secrets. The request body limit is 40 MB; use the CLI for larger files.

**First production start:** the API refuses to start until every required source has a valid, current version, so run the import (as a Job,
with the same database settings) first. The same applies to a restart after a list has gone stale.

Each version records source, jurisdiction, licence basis, dataset version, publication and effective dates, retrieval time, SHA-256 of the file
and of the parsed entities, signing identity, parser result (including additions and delistings) and who activated it.

## When screening is blocked

A required source that is missing, empty, below `min_entries`, synthetic, stale (`max_age_days` since last successful import), expired
(`max_publication_age_days`), altered in the database, or followed by an unresolved failed or held import blocks screening. New cases wait in
`SCREENING`; G3 approval, contracting completion, G4 and emergency approval are refused (`E_SCREENING_BLOCKED`). `/readyz` reports
`screening_blocked`, and `vro_screening_blocked` is exported for alerting.

| Situation | Resolution (role `admin`, written rationale) |
|---|---|
| Stale or missing | Import a current file |
| Failed or rejected refresh, active list still valid | Import a good file, or `sanctions resolve <version>` |
| Held (too many delistings) | Verify with the publisher, then `sanctions activate <version>` |
| Faulty publication activated | `sanctions activate <earlier version>` (rollback; freshness checks still apply) |

HTTP equivalents: `GET /v1/admin/sanctions`, `POST /v1/admin/sanctions/{version}/activate|resolve`.

## Re-screening

Every activation or refresh re-screens live cases in all tenants. A human decision is carried forward only when the same subject matches a
byte-identical entry of the same source; otherwise the old result is marked superseded (kept as history), and a G1 review task or AML question
records the list versions and stale decisions. A confirmed match on a later-stage case suspends the vendor. Approvals also re-check that the
case was screened against the versions currently active, so a missed fan-out cannot let a stale screening through. In queue mode
the fan-out is one `rescreen` job per tenant; otherwise it runs inside the import request.
