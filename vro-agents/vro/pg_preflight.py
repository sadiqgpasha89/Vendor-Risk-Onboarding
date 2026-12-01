"""Verify, from the application's own connection, that PostgreSQL really enforces tenant isolation. Used at production start-up, by /readyz
and by `python -m vro.cli db verify`. Anything unexpected is a problem: the check fails closed.
"""
from __future__ import annotations

# tables with a tenant_id column, isolated by a policy on it
TENANT_TABLES = ("tenant", "vendor", "ownership_edge", "cases", "documents", "doc_chunks", "claims", "screening_results", "assessments", "findings",
                 "questions", "approvals", "gate_tasks", "agent_runs", "drafts", "feedback", "policy_activations", "idempotency", "jobs", "document_blobs", "evidence_waivers", "llm_budgets", "llm_calls")
# tables without tenant_id, isolated through their parent
CHILD_TABLES = {"claim_evidence": "claims", "claim_versions": "claims", "tool_calls": "agent_runs"}
# deployment-wide tables that hold no tenant data
GLOBAL_TABLES = ("flags", "nonces", "schema_migrations", "sanctions_versions", "policy_versions", "policy_signoffs", "policy_activation_log", "llm_releases", "llm_release_reviews")
POLICIES = {**{t: {"tenant_isolation": "*"} for t in (*TENANT_TABLES, *CHILD_TABLES)}, "audit_events": {"audit_insert": "a", "audit_read": "r"}}
SETTING = "app.tenant_id"


def preflight(conn, schema: str, migrations: list[str], app_role: str = "vro_app") -> list[str]:
    """`conn` is a connection as the application role, returning dict rows. Returns every problem found."""
    p: list[str] = []

    def rows(sql: str, params: tuple = ()):
        return conn.execute(sql, params).fetchall()

    me = rows("SELECT current_user AS u, session_user AS s")[0]
    user = me["u"]
    if me["s"] != user:
        p.append(f"session user '{me['s']}' differs from current user '{user}' (SET ROLE can be undone)")
    # the role, and every role it can switch to, must be unable to bypass row-level security
    for r in rows("SELECT rolname, rolsuper, rolbypassrls, rolcreaterole FROM pg_roles WHERE pg_has_role(current_user, oid, 'MEMBER')"):
        bad = [w for w, k in (("superuser", "rolsuper"), ("BYPASSRLS", "rolbypassrls"), ("CREATEROLE", "rolcreaterole")) if r[k]]
        if bad:
            p.append(f"application role '{user}' is or can become '{r['rolname']}', which has {', '.join(bad)}")
    if not rows("SELECT 1 AS x FROM pg_roles WHERE rolname=%s AND pg_has_role(current_user, oid, 'MEMBER')", (app_role,)):
        p.append(f"application role '{user}' is not a member of '{app_role}'")
    if rows("SELECT has_schema_privilege(current_user, %s, 'CREATE') AS c", (schema,))[0]["c"]:
        p.append(f"application role '{user}' may create objects in schema '{schema}'")

    done = set()
    if rows("SELECT to_regclass(format('%%I.schema_migrations', %s::text)) AS t", (schema,))[0]["t"]:
        done = {r["version"] for r in rows(f'SELECT version FROM "{schema}".schema_migrations')}
    missing = sorted(set(migrations) - done)
    if missing:
        p.append("migrations not applied: " + ", ".join(missing))

    tables = {r["relname"]: r for r in rows(
        "SELECT c.relname, c.relrowsecurity, pg_has_role(current_user, c.relowner, 'MEMBER') AS owns, "
        "has_table_privilege(current_user, c.oid, 'TRUNCATE') AS can_truncate "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relkind IN ('r','p','v','m','f')", (schema,))}
    for name in sorted(set(POLICIES) - set(tables)):
        p.append(f"table '{name}' is missing")
    for name, t in sorted(tables.items()):
        if name not in POLICIES and name not in GLOBAL_TABLES:
            p.append(f"unexpected relation '{name}' with no declared isolation")
        if t["owns"]:
            p.append(f"application role owns (or can act as the owner of) '{name}'")
        if t["can_truncate"]:
            p.append(f"application role may TRUNCATE '{name}'")
        if name in POLICIES and not t["relrowsecurity"]:
            p.append(f"row-level security is disabled on '{name}'")

    found: dict[str, dict] = {}
    for r in rows("SELECT c.relname, pol.polname, pol.polcmd, pol.polpermissive, pg_get_expr(pol.polqual, pol.polrelid) AS qual, "
                  "pg_get_expr(pol.polwithcheck, pol.polrelid) AS chk FROM pg_policy pol JOIN pg_class c ON c.oid=pol.polrelid "
                  "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s", (schema,)):
        found.setdefault(r["relname"], {})[r["polname"]] = r
    for table, expected in POLICIES.items():
        if table not in tables:
            continue
        have = found.get(table, {})
        for extra in sorted(set(have) - set(expected)):
            p.append(f"unexpected policy '{extra}' on '{table}' (permissive policies widen access)")
        for name, command in expected.items():
            pol = have.get(name)
            if not pol or pol["polcmd"] != command:
                p.append(f"policy '{name}' is missing or has the wrong command on '{table}'")
                continue
            needed = CHILD_TABLES.get(table, SETTING)
            exprs = [pol["qual"]] if command == "r" else [pol["chk"]] if command == "a" else [pol["qual"], pol["chk"]]
            for e in exprs:
                if not e or needed not in e or (table not in CHILD_TABLES and "tenant_id" not in e):
                    p.append(f"policy '{name}' on '{table}' does not restrict rows by {needed}")
                    break

    if "audit_events" in tables:
        a = rows("SELECT has_table_privilege(current_user, c.oid, 'UPDATE') AS u, has_table_privilege(current_user, c.oid, 'DELETE') AS d "
                 "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relname='audit_events'", (schema,))[0]
        if a["u"] or a["d"]:
            p.append("application role may UPDATE or DELETE audit_events")
    for r in rows("SELECT p.proname, has_function_privilege(current_user, p.oid, 'EXECUTE') AS x FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                  "WHERE n.nspname=%s AND p.prosecdef", (schema,)):
        if r["x"] and r["proname"] not in ("vro_audit_tail", "vro_list_tenants"):
            p.append(f"application role may execute the privileged function '{r['proname']}'")
    return p
