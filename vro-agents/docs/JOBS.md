# Jobs and workers

## What is queued

In queue mode (`VRO_JOB_MODE=queue`, forced in production and staging):

| Kind | Work | Queued by |
|---|---|---|
| `advance` | automated case stages: intake, screening, tiering, document analysis, assessment, verification | case creation, uploads, human decisions, `advance?async=1` |
| `document` | scan and parse one uploaded file (DOCUMENTS.md) | uploads |
| `rescreen` | re-screen one tenant's live cases | sanctions list changes |
| `sweep` | staleness, expiry and SLA sweep | `POST /v1/admin/sweep` |

Uploaded files are processed by `document` jobs (scan, text extraction, OCR). Policy evaluation and audit-chain verification
are synchronous administrator calls. `inline` mode (local and test default) runs stages in the request.

## Semantics

* One live job per tenant and key (`advance:<case>`). A wake-up for a running job makes it run once more.
* Claim = lease of `JOB_LEASE_S`, renewed every third of it. A killed or hung worker's job is claimed again after the lease expires; the old
  attempt can no longer record a result.
* Delivery is **at-least-once**. Stages commit their results atomically, so repeating one creates no duplicate state changes, gate tasks,
  claims, findings, questions, drafts or audit events. Model calls made by an interrupted attempt are repeated (and paid for again).
* Failure: retried with exponential backoff from `JOB_BACKOFF_S`, `JOB_MAX_ATTEMPTS` times, then `DEAD`. Policy refusals, missing records,
  invalid data and exhausted budgets are `FAILED` immediately. A kill switch defers the job without using an attempt.
* Shutdown (SIGTERM): no new claims, `JOB_DRAIN_S` to finish, the rest handed back immediately.
* Limits: `JOB_WORKERS` threads per process, `JOB_TENANT_CONCURRENCY` running jobs per tenant across all workers, least-busy tenant first.
  Beyond `JOB_MAX_QUEUED_PER_TENANT` waiting jobs, `advance?async=1` answers 429 `E_QUEUE_FULL`. Follow-ups of actions already committed are
  always accepted.

## Operating

Metrics on `/metrics`: `vro_jobs{status}`, `vro_jobs_tenant{tenant,status}`, `vro_job_retries_total{tenant}`,
`vro_job_oldest_queued_age_seconds`. Under row-level security these come from per-tenant queries and expose tenant ids: keep `/metrics` internal.

Alert on: oldest queued age above 15 minutes; any `DEAD` job; rising retries.

| Symptom | Action |
|---|---|
| Queue age grows | check workers are running and healthy; add replicas or threads; check model latency |
| `DEAD` jobs | `GET /v1/admin/jobs`, fix the cause, `POST /v1/admin/jobs/{id}/retry` |
| Job `RUNNING` with an expired lease | no action: the next free worker takes it over |
| Pausing agents | kill switch: jobs are deferred, nothing is lost |
