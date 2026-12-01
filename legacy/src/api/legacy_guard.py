"""The legacy API has no tenant isolation or role authorization, so it refuses to start unless someone deliberately runs it as a local demo."""
import os

PRODUCTION = {"prod", "production", "staging"}
OPT_IN = "LEGACY_DEMO_ENABLED"


def ensure_demo_only(*app_envs: str, environ=None) -> None:
    environ = os.environ if environ is None else environ
    envs = {str(e).strip().lower() for e in (*app_envs, environ.get("APP_ENV", "")) if e}
    if envs & PRODUCTION:
        raise RuntimeError("The legacy API is disabled in production and staging. Use the canonical application in vro-agents/ (docs/MIGRATION.md).")
    if environ.get(OPT_IN) != "1":
        raise RuntimeError(f"The legacy API is archived and disabled. To run it as a local demo with synthetic data only, set {OPT_IN}=1.")
