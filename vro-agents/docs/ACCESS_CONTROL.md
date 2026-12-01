# Access control

## Layers

1. **Authentication**: OIDC JWT carrying a role and a tenant claim (`docs/SECURITY.md`). Development tokens only with `VRO_DEV_AUTH=1`, which
   production refuses.
2. **Route permission**: one table, `AUTHZ` in `vro/api.py`. Every authenticated route is listed there; a test fails otherwise.
3. **Record and rule checks**: `vro/workflow.py` enforces tenant ownership, own-case visibility, gate roles and segregation of duties, so the
   CLI and webhooks obey them too.
4. **Database isolation**: PostgreSQL row-level security (`docs/POSTGRES.md`).

Only `/healthz`, `/readyz` and `/metrics` are unauthenticated (keep `/metrics` on the cluster network). Webhooks authenticate with HMAC.

## Role / permission matrix

Source of truth: `policy/packs/default/gates.yaml` (this table is checked by a test).

| Role | Permissions |
|---|---|
| `sponsor` | `create_case`, `read_own`, `answer_sponsor_question`, `finding_dispute` |
| `analyst` | `read`, `upload`, `gate:G0`, `case_advance`, `case_hold`, `material_change`, `contracting`, `finding_disposition`, `finding_dispute`, `answer_question`, `comms_draft`, `document_download`, `document_review` |
| `senior_analyst` | `read`, `upload`, `gate:G0`, `gate:G2`, `gate:G3`, `case_advance`, `case_hold`, `material_change`, `contracting`, `finding_disposition`, `finding_dispute`, `answer_question`, `comms_draft`, `document_download`, `evidence_waive`, `document_review` |
| `aml` | `read`, `gate:G1`, `answer_addressed` |
| `infosec` | `read`, `gate:G3`, `material_change`, `finding_disposition`, `finding_dispute`, `answer_question`, `document_download`, `document_review` |
| `legal` | `read`, `gate:G3`, `contracting`, `material_change`, `finding_disposition`, `finding_dispute`, `answer_question`, `document_download`, `document_review`, `policy_signoff_legal` |
| `manager` | `read`, `gate:G4_T3`, `gate:G4_T4`, `finding_disposition`, `answer_addressed` |
| `senior_risk` | `read`, `gate:G4_T2`, `gate:G4_T3`, `gate:G4_T4`, `finding_disposition`, `accept_high_risk`, `answer_addressed`, `evidence_waive`, `policy_signoff_risk_owner`, `model_review` |
| `committee` | `read`, `gate:G4_T1`, `gate:G4_T2`, `gate:G4_T3`, `gate:G4_T4`, `finding_disposition`, `accept_high_risk`, `answer_addressed`, `evidence_waive`, `policy_signoff_risk_owner`, `model_review` |
| `head_tprm` | `read`, `gate:GX`, `answer_addressed` |
| `admin` | `read`, `admin`, `kill_switch`, `policy_activate`, `document_delete` |
| `compliance` | `read`, `policy_signoff_compliance`, `model_review` |
| `auditor` | `read`, `audit_export`, `document_download` |

| Gate | Decided by | Gate | Decided by |
|---|---|---|---|
| G0 entity link | analyst, senior_analyst | G4 tier 1 | committee |
| G1 sanctions | aml | G4 tier 2 | senior_risk, committee |
| G2 tier | senior_analyst | G4 tier 3-4 | manager, senior_risk, committee |
| G3 findings | analyst, senior_analyst, infosec, legal | GX emergency | head_tprm |

Common job titles map as follows (configure with `OIDC_ROLE_MAP`): analyst = `analyst` / `senior_analyst`; vendor manager (business owner) =
`sponsor`; compliance officer = `compliance` (policy sign-off), `aml` (screening); risk manager = `manager` / `senior_risk` / `committee` / `head_tprm`;
auditor = `auditor`; administrator = `admin`.

## Segregation of duties

* The requester of a case takes no risk decision on it (G1, G2, G3, finding disposition, G4, GX).
* The G3 preparer cannot give the G4 approval.
* Accepting a HIGH or CRITICAL risk needs `accept_high_risk`, a rationale and a future expiry.
* Evidence waivers need `evidence_waive`; the requester cannot waive evidence for their own case.
* Policy activation needs a second administrator and a passing evaluation run; in enforced mode also three independent sign-offs
  (POLICY_GOVERNANCE.md).
* A held case resumes only at the stage it was held from.

## Tenancy

Every case, document, claim, job and vendor lookup is limited to the caller's tenant; a foreign record answers `404 E_NOT_FOUND`, the same as a
missing one. `read_own` roles get the same answer for other people's cases. Kill switches, policy activation and sanctions list decisions affect
all tenants, so they additionally require the caller's tenant to equal `VRO_PLATFORM_TENANT`. The `vendor-portal` webhook is a trusted system
integration: whoever holds its secret can upload for any tenant, so give it only to a portal that enforces tenancy itself.

## Upgrading

* `sponsor` can now read only their own cases and no longer sees KPIs or vendor timelines.
* Anyone who was acting without the permission above (for example holding, resuming or advancing cases) now receives 403.
* Set `VRO_PLATFORM_TENANT` in production.
* Custom policy packs must add the new permissions (`read_own`, `case_advance`, `case_hold`, `material_change`, `contracting`,
  `finding_disposition`, `finding_dispute`, `answer_addressed`, `accept_high_risk`, `document_download`,
  `evidence_waive`, `document_delete`, `document_review`, `policy_signoff_*`, `model_review`) or those actions will be refused.
