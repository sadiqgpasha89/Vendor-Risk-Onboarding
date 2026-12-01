# ADR-0015: vro-agents is the canonical application

**Status:** accepted.

**Context.** The repository shipped two applications with different workflows, persistence and controls. The root commands and Compose file
launched the older FastAPI one, including a Celery worker whose module did not exist.

**Decision.** `vro-agents/` is canonical. The FastAPI application moves to `legacy/`, demo only. Root `Makefile` and `docker-compose.yml` wrap
`vro-agents/`. We do not harden the legacy application or migrate its data.

**Why.** vro-agents already has human gates, segregation of duties, an evidence ledger, tenant scoping, OIDC, PostgreSQL migrations and merge-gating
evaluations. Bringing the legacy app to that level means rebuilding it.

**Consequences.** Legacy API clients must move (see `docs/MIGRATION.md` at the repository root). Features that exist only in legacy (ML scoring,
prompt registry API, dashboards) are not offered. The folder stays nested so history and relative paths are preserved.
