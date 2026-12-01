# ADR-0012 Postgres RLS opt-in

Status: accepted

## Context
Defence in depth for tenant isolation.

## Decision
Tenant GUC + policies behind VRO_PG_RLS; SECURITY DEFINER audit functions.

## Consequences
Needs non-owner app role; untested here.

## Update (2026-12-01)
Row-level security is now mandatory in production and checked at start-up and readiness. CI tests it against PostgreSQL (`tests/test_pg_rls.py`).
