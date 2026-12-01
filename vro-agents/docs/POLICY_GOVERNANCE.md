# Policy governance

> **Nothing in the shipped policy is approved.** Weights, thresholds, country lists, evidence matrix and regional requirements are
> illustrative engineering defaults. Every provenance record is an empty stub, no compliance, legal or risk-owner sign-off exists, and the
> bundled benchmark is synthetic. A production deployment therefore **refuses to tier, assess or approve** until your institution completes
> the steps below.

## What a policy version is

A snapshot of the pack's `scoring.yaml`, `gates.yaml` (without role permissions), all region packs and `provenance.yaml`, identified as
`pack@hash`. Versions, sign-offs and activations are append-only database records. Each assessment and approval stores the version it used,
and the approval packet shows it with the scoring version and every assumption.

## Provenance

`policy/packs/<pack>/provenance.yaml` has an accountable pack `owner` and one record per decision item (scoring parameters, floors, unknown
handling, gate thresholds, evidence matrix per tier, each regional requirement, each finding rule). Run
`python -m tools.provenance_scaffold <pack>` after adding rules. Each record needs:

| Field | Meaning |
|---|---|
| `class` | `regulatory` (a legal or supervisory requirement) or `business` (configurable risk appetite) |
| `source` | regulatory items: `instrument`, `section` (exact article), `url`, checked against the authoritative text |
| `applicability` | which entities, services and jurisdictions |
| `effective_date`, `review_due` | both enforced; an overdue review stops decisions |
| `owner`, `reviewed_by`, `status: reviewed` | accountable people |

The software checks that fields are present and dates valid. **It cannot check that a citation is correct**: that is the reviewers' task.

## Benchmark

`evals/benchmark.py` reports tier accuracy and per-tier, per-domain and per-jurisdiction precision, recall, false positives and false
negatives. For a production activation set `VRO_POLICY_BENCHMARK` to your own file with `kind: reviewed`, `independent: true`,
`reviewed_by`, thresholds, and case folders prepared by someone independent of the rule authors. Rules a case does not list under
`expected_rules` or `absent_rules` are not scored. The bundled synthetic file is regression evidence only and can never support sign-off.
A representative benchmark and institution-approved risk appetite **do not exist yet**.

## Activation (platform tenant)

1. `POST /v1/admin/policy/requests {"pack": "default", "effective_from"?: "2027-01-01"}` by an administrator: records the snapshot.
2. `POST .../{id}/eval`: enforced mode runs the reviewed benchmark.
3. `POST .../{id}/signoffs {"capacity": "compliance"|"legal"|"risk_owner", "rationale", "benchmark_sha256"?}`: roles `compliance`, `legal`,
   and `senior_risk`/`committee`; three different people, none the requester.
4. `POST .../{id}/approve` by a second administrator who signed none of them. Refused if files changed since step 1, provenance is incomplete
   or a sign-off is missing.

Scheduled activations take effect on their date in every replica and worker. **Rollback:** request `{"version": "<previously activated>"}`
and have a second administrator approve; the version must still pass the provenance dates. `GET /v1/admin/policy` shows the state and every
problem. Changing files alone changes nothing in enforced mode.

## Policy changes during a case

G3, contracting completion and G4 require the latest assessment to use the version in force. Otherwise the case returns to `TIERING`, is
confirmed again where required and reassessed; earlier assessments and approvals are kept unchanged.

## Unknown inputs

`scoring.unknowns` sets, for unknown country, jurisdiction without a pack, missing or unrecognised industry, unknown data class, unconfirmed
subcontractors, undeclared ownership and unknown spend, the factor used and an optional tier floor. Each is listed on the assessment. Defaults:
unknown data class floors at tier 2, unknown country at tier 3; the rest record the assumption without a floor.

## Jurisdictions

Region packs exist for EU, IN and US. Several jurisdictions combine their evidence and clauses (union). Thresholds such as breach-notice
hours are global, not per jurisdiction. `UK` and `OTHER` have no pack and are flagged on the assessment.

## Modes

`VRO_POLICY_GOVERNANCE=enforced` is forced in production and staging. `demo` (local and test default) uses the files on disk, still records
versions, and supports activation with the synthetic evaluation gate.
