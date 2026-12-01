# ADR-0016: Durable job queue in the application database

**Status:** accepted. Supersedes the execution part of ADR-0010.

**Context.** Jobs ran in a thread pool inside the API process: lost on restart, not shared between replicas, de-duplicated by an in-process lock.

**Decision.** A queue in the existing database with separate worker processes (`python -m vro.worker`): atomic de-duplication by a partial
unique index, compare-and-set claims, leases with heartbeats, attempt fencing, backoff, dead letters and per-tenant concurrency limits.

**Why not Temporal or Celery.** Both add a stateful service to run and secure. The work is a short, idempotent state machine whose state already
lives in the database, tenant isolation (RLS) applies to jobs unchanged, and no second store can disagree with the first. Redis stays optional.

**Consequences.** Delivery is at-least-once, so every stage must be safe to repeat: stage results commit atomically and a test kills a worker at
every write. Each poll visits each tenant, which suits tens or hundreds of tenants, not many thousands; revisit then (or move to Temporal,
ADR-0003). Throughput is bounded by database writes.
