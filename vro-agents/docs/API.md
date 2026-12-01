# HTTP API

Served by `vro.api:create_app`. This table lists every route; a test fails if one is missing. Request and response contracts are in `contracts/`.

**Authentication:** `Authorization: Bearer <token>`: an OIDC JWT, or `dev.<user>.<role>[.<tenant>]` in local development. With several roles, pick one
using `X-VRO-Role`. Every case, vendor and job lookup is limited to the caller's tenant; another tenant's record answers 404. Role permissions are
defined in `policy/packs/default/gates.yaml`.

**Errors:** `{"error": {"code", "message", "trace_id"}}`.

| Method | Path | Permission | Purpose |
|---|---|---|---|
| GET | `/healthz` | public | Liveness |
| GET | `/readyz` | public | Readiness |
| GET | `/metrics` | public; keep on the cluster network | Prometheus metrics |
| POST | `/v1/cases` | `create_case` | Create a case from a `VendorIntake` body (`Idempotency-Key` supported) |
| GET | `/v1/cases` | authenticated | List the tenant's cases; `?state=` |
| GET | `/v1/cases/{cid}` | authenticated | Case view: tasks, assessment, documents, findings, timeline |
| POST | `/v1/cases/{cid}/documents` | `upload` | JSON `{filename, content_base64, doc_type?}` or raw body with `X-Filename` |
| GET | `/v1/cases/{cid}/documents/{did}` | authenticated | Sanitised page text and citations |
| GET | `/v1/cases/{cid}/claims` | authenticated | Claims with evidence; `?predicate=&status=` |
| POST | `/v1/cases/{cid}/gates/{gate}` | gate role | Decide G0, G2, G3, G4 or request GX (`GateDecision` body) |
| POST | `/v1/cases/{cid}/screening/{sid}` | `gate:G1` | Disposition a screening match |
| POST | `/v1/cases/{cid}/findings/{fid}/disposition` | checked by the workflow | Accept risk or mark remediated |
| POST | `/v1/cases/{cid}/findings/{fid}/dispute` | checked by the workflow | Dispute a finding |
| POST | `/v1/cases/{cid}/questions/{qid}/answer` | checked by the workflow | Answer a question |
| POST | `/v1/cases/{cid}/actions/{action}` | checked by the workflow | `advance` (`?async=1`), `contracting-complete`, `proceed-with-gaps`, `hold`, `resume`, `material-change` |
| GET | `/v1/cases/{cid}/packet` | authenticated | Decision packet (HTML, or `?format=json`) |
| GET | `/v1/cases/{cid}/audit` | authenticated | Case audit events |
| GET | `/v1/audit/export` | `audit_export` | Tenant audit export with chain verification |
| GET | `/v1/vendors/{vid}/timeline` | authenticated | Vendor history |
| GET | `/v1/kpis` | authenticated | Tenant KPIs |
| GET | `/v1/admin/sanctions` | `admin` | Screening health, active list versions and history |
| POST | `/v1/admin/sanctions/{vid}/{action}` | `admin` | `activate` (rollback or accept a held version) or `resolve` (a failed refresh), with `rationale` |
| GET | `/v1/admin/status` | `admin` | Switches, policy, audit chain |
| POST | `/v1/admin/kill-switch` | `kill_switch` | Stop all agents or one |
| POST | `/v1/admin/policy/requests` | `policy_activate` | Request a policy pack activation |
| POST | `/v1/admin/policy/requests/{aid}/eval` | `policy_activate` | Run the evaluation gate |
| POST | `/v1/admin/policy/requests/{aid}/approve` | `policy_activate`, second person | Activate |
| POST | `/v1/admin/sweep` | `admin` | SLA, orphaned job and audit sweep |
| POST | `/v1/admin/audit/verify` | `admin` | Verify the audit chain |
| GET | `/v1/jobs/{jid}` | authenticated | Async job status |
| GET | `/v1/dev/scenarios` | dev auth only | List synthetic scenarios |
| POST | `/v1/dev/scenarios/{key}/load` | dev auth only | Load one as a case |
| POST | `/v1/webhooks/{source}` | HMAC signature | `sanctions-list-updated` (see SANCTIONS.md), `vendor-portal` |
