# PostgreSQL, roles and row-level security

PostgreSQL (with pgvector) and row-level security (RLS) are **mandatory in production and staging**. SQLite is for local development and
synthetic tests only. CI runs the isolation tests (`tests/test_pg_rls.py`) against `pgvector/pgvector:pg16` with two tenants.

## Roles

| Role | Login | Purpose | Must be |
|---|---|---|---|
| owner (e.g. `vro_owner`) | yes, migration job only | owns schema and tables, runs migrations | not used by the API |
| `vro_app` | no (group) | table privileges that policies apply to | created by migration 0003 |
| application login (e.g. `vro_api`) | yes: `VRO_DATABASE_URL` | serves requests | member of `vro_app` only; no SUPERUSER, BYPASSRLS, CREATEROLE, ownership |
| `vro_system` | no (group, BYPASSRLS) | may run `vro_audit_all()` | never granted to the application login |
| audit login (e.g. `vro_audit`) | yes: `VRO_DATABASE_URL_ADMIN` in the API | verifies the global audit chain | member of `vro_system`; not the owner |

## Install and upgrade, in order

```sql
-- once, as a database administrator
CREATE ROLE vro_owner LOGIN PASSWORD '...' CREATEROLE;      -- CREATEROLE lets migration 0003 create vro_app / vro_system
CREATE DATABASE vro OWNER vro_owner;
\c vro
CREATE EXTENSION IF NOT EXISTS vector SCHEMA public;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
```

`vro_system` has BYPASSRLS, which only a superuser (or, on PostgreSQL 16+, a role that itself has BYPASSRLS) may create. If the migration
fails on it, create both group roles first as the administrator:
`CREATE ROLE vro_app NOLOGIN; CREATE ROLE vro_system NOLOGIN BYPASSRLS;`.

```bash
VRO_PG_RLS=1 VRO_DATABASE_URL_ADMIN=postgresql://vro_owner:...@host/vro python -m vro.cli db migrate
```

```sql
-- once, after the first migration
CREATE ROLE vro_api   LOGIN PASSWORD '...' IN ROLE vro_app;
CREATE ROLE vro_audit LOGIN PASSWORD '...' IN ROLE vro_system;
```

Then verify with the application's credentials (exit code 0 = isolated):

```bash
VRO_PG_RLS=1 VRO_DATABASE_URL=postgresql://vro_api:...@host/vro python -m vro.cli db verify
```

Production processes never migrate. Run `db migrate` as a job before rolling out a new version. Migrations apply in file-name order; files
ending `_rls.sql` only when `VRO_PG_RLS=1`. A migration that adds a table must also add its policy and grants, and list it in
`vro/pg_preflight.py`, or verification fails.

## What is verified at start-up and by `/readyz`

The API refuses to start (and `/readyz` answers 503, re-checked every 30 s) when: the DSN is not PostgreSQL; RLS is off; the application role
is or can become superuser, BYPASSRLS or CREATEROLE, is not in `VRO_PG_APP_ROLE` (`vro_app`), owns a table, may create objects in the schema,
TRUNCATE a table, UPDATE or DELETE audit events, or execute a privileged function; a migration is missing; a table has no declared isolation;
RLS is disabled on a protected table; or a policy is missing, altered or joined by an extra one.

The policy check confirms each expected policy refers to the tenant setting or parent table. It does not prove an arbitrary rewritten
expression is correct: restrict who can run DDL, and run the isolation tests after changing policies.

## Isolation model

Each transaction sets `app.tenant_id` from the authenticated tenant; without it no tenant rows are visible. `claim_evidence`, `claim_versions`
and `tool_calls` inherit through their parent. Audit rows can be written only for the current tenant (or as tenant-less system events) and read
only by their tenant. `flags`, `nonces`, `schema_migrations` and `sanctions_versions` are deployment-wide. `/metrics` counts that come from
tenant tables read zero under RLS.

## Other notes

* `EMBED_PROVIDER` / `VRO_EMBED_DIM` must match the embedding model; changing the dimension needs a new migration and re-indexing.
* Migrate SQLite data: `python -m tools.migrate_sqlite_to_pg --sqlite data/vro.db --dsn "$VRO_DATABASE_URL_ADMIN"` (verifies the audit chain).
* Tests: `VRO_TEST_DATABASE_URL=postgresql://<admin>@host/db make test`.
* JSON columns are JSONB, timestamps ISO TEXT, audit payload TEXT for exact hashing, audit appends serialised by an advisory lock.
