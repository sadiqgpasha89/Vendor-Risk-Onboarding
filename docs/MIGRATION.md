# Deprecation of the legacy FastAPI API

**Decision (see [ADR-0015](../vro-agents/docs/adr/0015-canonical-application.md)):** `vro-agents/` is the only supported application. The code
formerly in `src/` now lives in [`legacy/`](../legacy/) as an archived demo. Root `make` targets and `docker-compose.yml` no longer start it.

There is **no automatic data migration**. The two data models differ in ownership, evidence and audit semantics, and legacy records have no
tenant owner or verifiable evidence, so importing them would manufacture provenance. Re-onboard active vendors as new cases and upload their
evidence again. Keep a backup of the legacy database for as long as your record-retention policy requires.

The legacy API is **disabled**: it refuses to start unless `LEGACY_DEMO_ENABLED=1`, and always refuses in production or staging.
The canonical access-control model is in [ACCESS_CONTROL.md](../vro-agents/docs/ACCESS_CONTROL.md).

## Endpoint mapping

| Legacy | Canonical |
|---|---|
| `GET /health`, `GET /status` | `GET /healthz`, `GET /readyz`, `GET /v1/admin/status` |
| `POST /api/v1/vendors` + `POST /api/v1/workflows/vendor-onboarding` | `POST /v1/cases` (creates the vendor and starts the workflow) |
| `GET /api/v1/vendors`, `GET /api/v1/vendors/{id}` | `GET /v1/cases`, `GET /v1/cases/{cid}`, `GET /v1/vendors/{vid}/timeline` |
| `POST /api/v1/vendors/{id}/documents` | `POST /v1/cases/{cid}/documents` |
| `GET /api/v1/workflows/{id}`, `.../log` | `GET /v1/cases/{cid}`, `GET /v1/cases/{cid}/audit` |
| `GET /api/v1/audit-logs` | `GET /v1/audit/export` |
| `POST /api/v1/vendors/batch-screen` | none: screening is a case stage with human disposition |
| `/api/v1/mlops/*`, `/api/v1/llmops/*`, `/api/v1/evals/*` | none over HTTP: run `make evals`; policy changes use `/v1/admin/policy/*` |
| `/api/v1/dashboards/stakeholder`, `/api/v1/monitoring/*` | `GET /v1/kpis`, `GET /metrics` |

## What clients must change

- **Authentication:** OIDC bearer tokens carrying a role and a tenant claim (`dev.` tokens only in local development). The legacy app's own
  user table and passwords are not used.
- **Workflow:** humans decide gates through `POST /v1/cases/{cid}/gates/{gate}`; there is no automatic approval.
- **Configuration:** `vro-agents/.env.example`. Legacy variables such as `SECRET_KEY` and `CELERY_*` have no effect.
- **Infrastructure:** PostgreSQL with pgvector and optional Redis. No Celery, Flower, MLflow or Jaeger services.
