# Runbook

These procedures have not been rehearsed in a deployment. CI runs the Docker Compose stack (API, worker, PostgreSQL, Redis) end to end, but the
Kubernetes manifests in `infra/k8s`, which this runbook assumes, have never been applied to a cluster. Adapt names. Backup and restore are
untested; see [BUILD_LOG.md](BUILD_LOG.md).

## Endpoints
`/healthz` liveness · `/readyz` readiness (DB, providers, kill switch; cheap) · `/metrics` Prometheus text (cluster-internal only) · `POST /v1/admin/audit/verify` full chain scan · `POST /v1/admin/sweep` SLA/orphan sweep (also run by CronJob) · `POST /v1/admin/kill-switch`.

## SLOs (proposed, not measured)
API p95 < 500 ms for reads; advance (async) accepted < 1 s; 99.5 % availability; audit chain verifies 100 %.
Alerts: `/readyz` failing > 2 min; 5xx > 2 %; circuit breaker open > 5 min; `vro_rate_limited_total` spike; job queue age > 15 min; audit verify failure (page immediately).

## Routine
- Start: run the migration job (`python -m vro.cli db migrate`, [POSTGRES.md](POSTGRES.md)), then roll the API and worker Deployments.
- Stop: scale workers to 0; they drain, hand unfinished jobs back, and the next worker continues them ([JOBS.md](JOBS.md)).
- Kill switch: `POST /v1/admin/kill-switch {"on": true}` (admin) stops agent runs; humans can still review.

## Incidents
**LLM provider outage / circuit open** — Symptom: degraded stats, `breaker open` errors. Action: system falls back to rules unless `LLM_ALLOW_FALLBACK=0`. Check provider status, key, quota. To force rules: set `LLM_PROVIDER=rules`, restart. Cases already in flight continue deterministically.

**Budget exceeded** — Agents stop with a budget error. Raise `LLM_BUDGET_*` only with approval, or switch to rules.

**Audit chain break (SEV1)** — `/v1/admin/audit/verify` returns a first bad seq. Freeze approvals (kill switch), snapshot the DB, do not "repair" rows. Compare with last backup and anchored head hash; open a security incident.

**Stuck or dead jobs** — see [JOBS.md](JOBS.md#operating). Expired leases are taken over automatically; dead jobs need an administrator.

**DB failover / restore** — Postgres: promote replica, update `VRO_DATABASE_URL`, `/readyz` must pass, then run audit verify. PITR restore: restore to new instance, verify chain, switch over.

**Sanctions screening blocked** (`vro_screening_blocked 1`): see [SANCTIONS.md](SANCTIONS.md#when-screening-is-blocked).

**Sanctions list update failure** — Screening and approval are blocked until an administrator imports a good file or resolves the failed attempt (SANCTIONS.md).

**OIDC/JWKS outage** — Cached keys are used (stale-cache fallback); new key IDs fail closed (401). Fix IdP reachability; do not enable dev auth.

**PDF parser failures** — Spike in REJECTED: check worker timeout/memory settings, tesseract/poppler presence in image (`/readyz` reports OCR availability), and sample files. Never raise rlimits without review.

**Rate-limit false positives** — Raise `RATE_LIMIT_*`; behind a proxy set `TRUSTED_PROXIES` so client IPs are right.

## Backup / DR
Postgres PITR (RPO ≤ 5 min target), daily logical dump, test restore monthly; document store/object storage versioned. RTO target 1 h (unvalidated).
