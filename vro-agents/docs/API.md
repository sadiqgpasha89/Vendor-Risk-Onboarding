# HTTP API

Served by `vro.api:create_app`. This table lists every route; a test fails if one is missing. Request and response contracts are in `contracts/`.

**Authentication:** `Authorization: Bearer <token>`: an OIDC JWT, or `dev.<user>.<role>[.<tenant>]` in local development. With several roles, pick one
using `X-VRO-Role`. Every case, vendor and job lookup is limited to the caller's tenant; another tenant's record answers 404. Permissions come from `policy/packs/default/gates.yaml`;
see [ACCESS_CONTROL.md](ACCESS_CONTROL.md).

**Errors:** `{"error": {"code", "message", "trace_id"}}`.

| Method | Path | Permission | Purpose |
|---|---|---|---|
| GET | `/healthz` | public | Liveness |
| GET | `/readyz` | public | Readiness; in production also verifies database tenant isolation |
| GET | `/metrics` | public; keep on the cluster network | Prometheus metrics |
| POST | `/v1/cases` | `create_case` | Create a case from a `VendorIntake` body (`Idempotency-Key` supported) |
| GET | `/v1/cases` | `read` or `read_own` | List the tenant's cases; `?state=` |
| GET | `/v1/cases/{cid}` | `read` or `read_own` | Case view: tasks, assessment, documents, findings, timeline |
| POST | `/v1/cases/{cid}/documents` | `upload` | JSON `{filename, content_base64, doc_type?}` or raw body with `X-Filename`. 201 processed, 202 queued, 422 refused, 503 storage failed |
| GET | `/v1/cases/{cid}/documents/{did}` | `read` or `read_own` | Sanitised page text and citations |
| GET | `/v1/cases/{cid}/documents/{did}/original` | `document_download` | The stored bytes (never for unscanned or quarantined files) |
| POST | `/v1/cases/{cid}/documents/{did}/review` | `document_review` | `ACCEPT` or `REJECT` a `NEEDS_REVIEW` file, with `rationale` |
| GET | `/v1/cases/{cid}/documents/{did}/pages/{page}/image` | `read` or `read_own` | Stored image of a page that could not be read reliably |
| POST | `/v1/cases/{cid}/documents/{did}/delete` | `document_delete` | Delete content with `rationale` (see DOCUMENTS.md) |
| POST | `/v1/cases/{cid}/evidence-waivers` | `evidence_waive` | Waive `doc_type` or set aside `doc_id`, with `rationale`, optional `expires_at` |
| GET | `/v1/cases/{cid}/claims` | `read` or `read_own` | Claims with evidence; `?predicate=&status=` |
| POST | `/v1/cases/{cid}/gates/{gate}` | a gate role | Decide G0, G2, G3, G4 or request GX (`GateDecision` body) |
| POST | `/v1/cases/{cid}/screening/{sid}` | `gate:G1` | Disposition a screening match |
| POST | `/v1/cases/{cid}/findings/{fid}/disposition` | `finding_disposition` | Accept risk or mark remediated |
| POST | `/v1/cases/{cid}/findings/{fid}/dispute` | `finding_dispute` | Dispute a finding |
| POST | `/v1/cases/{cid}/questions/{qid}/answer` | `answer_question` or `answer_sponsor_question` or `answer_addressed` | Answer a question |
| POST | `/v1/cases/{cid}/actions/{action}` | `case_advance` or `case_hold` or `material_change` or `contracting` | `advance` (`?async=1`), `contracting-complete`, `proceed-with-gaps`, `hold`, `resume`, `material-change` |
| GET | `/v1/cases/{cid}/packet` | `read` or `read_own` | Decision packet (HTML, or `?format=json`) |
| GET | `/v1/cases/{cid}/audit` | `read` or `read_own` | Case audit events |
| GET | `/v1/audit/export` | `audit_export` | Tenant audit export with chain verification |
| GET | `/v1/vendors/{vid}/timeline` | `read` | Vendor history |
| GET | `/v1/kpis` | `read` | Tenant KPIs |
| GET | `/v1/admin/llm` | `admin` or `model_review` | Current model release, approval state, submitted reports |
| POST | `/v1/admin/llm/reports` | `admin` | Submit a `{report}` from `evals.live` for the configured release |
| POST | `/v1/admin/llm/reports/{rid}/review` | `model_review` | `APPROVE` or `REJECT` with `rationale` (not the submitter) |
| GET | `/v1/admin/jobs` | `admin` | The tenant's jobs by `?status=` (default `DEAD`) |
| POST | `/v1/admin/jobs/{jid}/retry` | `admin` | Re-queue a dead or failed job |
| GET | `/v1/admin/sanctions` | `admin` | Screening health, active list versions and history |
| POST | `/v1/admin/sanctions/{vid}/{action}` | `admin` | `activate` (rollback or accept a held version) or `resolve` (a failed refresh), with `rationale` |
| GET | `/v1/admin/status` | `admin` | Switches, policy, audit chain |
| POST | `/v1/admin/kill-switch` | `kill_switch` | Stop all agents or one |
| GET | `/v1/admin/policy` | `policy_activate` or `policy_signoff_compliance` or `policy_signoff_legal` or `policy_signoff_risk_owner` | Governance state, problems, requests and sign-offs |
| POST | `/v1/admin/policy/requests/{aid}/signoffs` | `policy_signoff_compliance` or `policy_signoff_legal` or `policy_signoff_risk_owner` | Sign a request in one `capacity` |
| POST | `/v1/admin/policy/requests` | `policy_activate` | Request activation of a `pack` (optional `effective_from`) or rollback to a `version` |
| POST | `/v1/admin/policy/requests/{aid}/eval` | `policy_activate` | Run the evaluation gate |
| POST | `/v1/admin/policy/requests/{aid}/approve` | `policy_activate`, second person | Activate |
| POST | `/v1/admin/sweep` | `admin` | SLA, staleness and audit sweep (queued as a job in queue mode) |
| POST | `/v1/admin/audit/verify` | `admin` | Verify the audit chain |
| GET | `/v1/jobs/{jid}` | `read` or `read_own` | Async job status |
| GET | `/v1/dev/scenarios` | `read` or `create_case` | List synthetic scenarios |
| POST | `/v1/dev/scenarios/{key}/load` | `create_case` | Load one as a case |
| POST | `/v1/webhooks/{source}` | HMAC signature | `sanctions-list-updated` (see SANCTIONS.md), `vendor-portal` |

In queue mode (always in production) actions that continue a case return its current state; poll the case, or the job from `advance?async=1`.
