"""Runtime settings, read from environment (see .env.example). No secrets in code."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader (KEY=VALUE, '#' comments, optional quotes). Real environment variables always win. No dependency needed."""
    p = path or ROOT / ".env"
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #", 1)[0].strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), v)


load_dotenv()


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


PRODUCTION_ENVS = ("prod", "production", "staging")
LOCAL_ENVS = ("local", "test", "dev", "development")


def is_production(app_env: str) -> bool:
    return app_env in PRODUCTION_ENVS


@dataclass
class Settings:
    app_env: str = field(default_factory=lambda: os.environ.get("APP_ENV", "local"))
    db_path: str = field(default_factory=lambda: os.environ.get("VRO_DB_PATH", str(ROOT / "data" / "vro.db")))
    database_url: str = field(default_factory=lambda: os.environ.get("VRO_DATABASE_URL", ""))          # set => PostgreSQL, else SQLite
    database_url_admin: str = field(default_factory=lambda: os.environ.get("VRO_DATABASE_URL_ADMIN", ""))   # owner/system role: migrations, audit verification
    pg_rls: bool = field(default_factory=lambda: os.environ.get("VRO_PG_RLS", "0") == "1")
    pg_app_role: str = field(default_factory=lambda: os.environ.get("VRO_PG_APP_ROLE", "vro_app"))   # role the app login must belong to
    pg_schema: str = field(default_factory=lambda: os.environ.get("VRO_PG_SCHEMA", ""))
    pg_pool_max: int = field(default_factory=lambda: int(_f("VRO_PG_POOL_MAX", 10)))
    # Embeddings for retrieval. "hashing" = offline stand-in. Others: ollama | google | openai (see vro/embeddings.py).
    embed_provider: str = field(default_factory=lambda: os.environ.get("EMBED_PROVIDER", "hashing"))
    embed_model: str = field(default_factory=lambda: os.environ.get("EMBED_MODEL", ""))
    embed_dim: int = field(default_factory=lambda: int(_f("VRO_EMBED_DIM", 512)))
    embed_base_url: str = field(default_factory=lambda: os.environ.get("EMBED_BASE_URL", ""))
    embed_api_key: str = field(default_factory=lambda: os.environ.get("EMBED_API_KEY", ""))
    pdf_ocr: bool = field(default_factory=lambda: os.environ.get("PDF_OCR", "1") == "1")
    ocr_langs: str = field(default_factory=lambda: os.environ.get("OCR_LANGS", "eng"))             # tesseract codes, e.g. eng+deu
    # languages the analysis can be trusted with (rules and prompts are English); others go to human review
    analysis_langs: str = field(default_factory=lambda: os.environ.get("ANALYSIS_LANGS", "en"))
    pdf_ocr_dpi: int = field(default_factory=lambda: int(_f("PDF_OCR_DPI", 200)))
    pdf_ocr_max_pages: int = field(default_factory=lambda: int(_f("PDF_OCR_MAX_PAGES", 60)))
    pdf_timeout_s: float = field(default_factory=lambda: _f("PDF_PARSE_TIMEOUT_S", 300))
    pdf_mem_mb: int = field(default_factory=lambda: int(_f("PDF_MEM_MB", 2048)))
    oidc_issuer: str = field(default_factory=lambda: os.environ.get("OIDC_ISSUER", ""))
    oidc_audience: str = field(default_factory=lambda: os.environ.get("OIDC_AUDIENCE", ""))
    oidc_jwks_url: str = field(default_factory=lambda: os.environ.get("OIDC_JWKS_URL", ""))
    oidc_role_claim: str = field(default_factory=lambda: os.environ.get("OIDC_ROLE_CLAIM", "roles"))
    oidc_tenant_claim: str = field(default_factory=lambda: os.environ.get("OIDC_TENANT_CLAIM", "tenant_id"))
    oidc_role_map: str = field(default_factory=lambda: os.environ.get("OIDC_ROLE_MAP", ""))     # JSON: {"idp-role": "internal-role"}
    rate_limit_rpm: int = field(default_factory=lambda: int(_f("RATE_LIMIT_RPM", 240)))         # reads, per principal
    rate_limit_write_rpm: int = field(default_factory=lambda: int(_f("RATE_LIMIT_WRITE_RPM", 60)))
    rate_limit_upload_rpm: int = field(default_factory=lambda: int(_f("RATE_LIMIT_UPLOAD_RPM", 20)))
    rate_limit_auth_fail_rpm: int = field(default_factory=lambda: int(_f("RATE_LIMIT_AUTH_FAIL_RPM", 20)))   # per client IP
    redis_url: str = field(default_factory=lambda: os.environ.get("REDIS_URL", ""))
    trusted_proxies: int = field(default_factory=lambda: int(_f("TRUSTED_PROXY_COUNT", 0)))     # hops of X-Forwarded-For to trust
    allowed_hosts: str = field(default_factory=lambda: os.environ.get("ALLOWED_HOSTS", ""))     # comma-separated Host allow-list
    api_threads: int = field(default_factory=lambda: int(_f("API_THREADS", 32)))
    job_workers: int = field(default_factory=lambda: int(_f("JOB_WORKERS", 4)))                     # threads per worker process
    # "queue": case advancement, re-screening and sweeps go to workers (always in production). "inline": run in the request (local/test default).
    job_mode: str = field(default_factory=lambda: os.environ.get("VRO_JOB_MODE", ""))
    # worker threads inside the API process (local convenience); -1 = automatic: JOB_WORKERS outside production, 0 in production
    job_embedded_workers: int = field(default_factory=lambda: int(_f("JOB_EMBEDDED_WORKERS", -1)))
    job_max_attempts: int = field(default_factory=lambda: int(_f("JOB_MAX_ATTEMPTS", 5)))
    job_lease_s: float = field(default_factory=lambda: _f("JOB_LEASE_S", 60))
    job_backoff_s: float = field(default_factory=lambda: _f("JOB_BACKOFF_S", 5))
    job_drain_s: float = field(default_factory=lambda: _f("JOB_DRAIN_S", 30))
    job_tenant_concurrency: int = field(default_factory=lambda: int(_f("JOB_TENANT_CONCURRENCY", 4)))
    job_max_queued_per_tenant: int = field(default_factory=lambda: int(_f("JOB_MAX_QUEUED_PER_TENANT", 1000)))
    log_level: str = field(default_factory=lambda: os.environ.get("LOG_LEVEL", "INFO"))
    policy_dir: str = field(default_factory=lambda: os.environ.get("VRO_POLICY_DIR", str(ROOT / "policy")))
    policy_pack: str = field(default_factory=lambda: os.environ.get("VRO_POLICY_PACK", "default"))
    # "enforced" (always in production/staging): decisions need a signed-off, provenance-complete policy version. "demo": the files on disk.
    policy_governance: str = field(default_factory=lambda: os.environ.get("VRO_POLICY_GOVERNANCE", ""))
    policy_benchmark: str = field(default_factory=lambda: os.environ.get("VRO_POLICY_BENCHMARK", ""))   # independently reviewed benchmark file
    # Sanctions lists (docs/SANCTIONS.md). Profile "demo" allows the synthetic list and is only the default in local/test environments;
    # production and staging always use "approved".
    sanctions_profile: str = field(default_factory=lambda: os.environ.get("VRO_SANCTIONS_PROFILE", ""))
    sanctions_config: str = field(default_factory=lambda: os.environ.get("VRO_SANCTIONS_CONFIG", ""))
    # The operator's own tenant: only its administrators may use actions that affect every tenant. Required in production.
    platform_tenant: str = field(default_factory=lambda: os.environ.get("VRO_PLATFORM_TENANT", ""))
    # LLM gateway. "rules" = offline deterministic provider (no network).
    # Live providers: ollama | google | openai (any OpenAI-compatible server) | anthropic.  See .env.example.
    llm_provider: str = field(default_factory=lambda: os.environ.get("LLM_PROVIDER", "rules"))
    llm_api_key: str = field(default_factory=lambda: os.environ.get("LLM_API_KEY", ""))
    llm_base_url: str = field(default_factory=lambda: os.environ.get("LLM_BASE_URL", ""))      # blank = provider default
    # Model ids are configuration, blank = a provider default (verify against the provider's current model list).
    llm_model_small: str = field(default_factory=lambda: os.environ.get("LLM_MODEL_SMALL", ""))
    llm_model_mid: str = field(default_factory=lambda: os.environ.get("LLM_MODEL_MID", ""))
    llm_model_large: str = field(default_factory=lambda: os.environ.get("LLM_MODEL_LARGE", ""))
    llm_timeout: float = field(default_factory=lambda: _f("LLM_TIMEOUT_S", 180))
    llm_num_ctx: int = field(default_factory=lambda: int(_f("LLM_NUM_CTX", 16384)))             # Ollama context window (its default is far too small)
    llm_ollama_schema: bool = field(default_factory=lambda: os.environ.get("LLM_OLLAMA_SCHEMA", "0") == "1")
    llm_json_mode: bool = field(default_factory=lambda: os.environ.get("LLM_JSON_MODE", "1") == "1")
    llm_price_in_per_m: float = field(default_factory=lambda: _f("LLM_PRICE_IN_PER_M", 0))      # USD per 1M tokens; 0 = unmetered (local)
    llm_price_out_per_m: float = field(default_factory=lambda: _f("LLM_PRICE_OUT_PER_M", 0))
    # If the live provider fails, fall back to the rules baseline? Keep OFF for evals (it would hide failures).
    llm_breaker_threshold: int = field(default_factory=lambda: int(_f("LLM_BREAKER_THRESHOLD", 5)))
    llm_breaker_reset_s: float = field(default_factory=lambda: _f("LLM_BREAKER_RESET_S", 30))
    llm_allow_fallback: bool = field(default_factory=lambda: os.environ.get("LLM_ALLOW_FALLBACK", "0") == "1")
    # monthly spend ceiling per tenant across all cases; 0 = no tenant ceiling
    budget_usd_tenant_month: float = field(default_factory=lambda: _f("BUDGET_USD_TENANT_MONTHLY", 0))
    # "enforced" (always in prod): a live model is used only if its exact release was reviewed and approved, with no rules fallback for
    # extraction or verification
    llm_governance: str = field(default_factory=lambda: os.environ.get("VRO_LLM_GOVERNANCE", ""))
    budget_usd: dict = field(default_factory=lambda: {
        1: _f("BUDGET_USD_T1", 60), 2: _f("BUDGET_USD_T2", 30), 3: _f("BUDGET_USD_T3", 10), 4: _f("BUDGET_USD_T4", 3)})
    review_floor: float = field(default_factory=lambda: _f("SCREEN_REVIEW_FLOOR", 0.80))
    max_upload_bytes: int = field(default_factory=lambda: int(_f("MAX_UPLOAD_BYTES", 25_000_000)))
    # External malware scanner command (exit 0 clean, 1 infected), e.g. "clamdscan --no-summary --fdpass", or "none". Production must set one.
    malware_scanner: str = field(default_factory=lambda: os.environ.get("VRO_MALWARE_SCANNER", ""))
    doc_retention_days: int = field(default_factory=lambda: int(_f("VRO_DOC_RETENTION_DAYS", 2555)))  # after a case is rejected or closed
    job_document_concurrency: int = field(default_factory=lambda: int(_f("JOB_DOCUMENT_CONCURRENCY", 2)))   # parser jobs per worker process
    max_pages: int = field(default_factory=lambda: int(_f("MAX_PAGES", 500)))
    # per-source identity for list updates: WEBHOOK_SECRET_SANCTIONS_<SOURCE_ID>, e.g. WEBHOOK_SECRET_SANCTIONS_OFAC_SDN
    sanctions_source_secrets: dict = field(default_factory=lambda: {
        k[len("WEBHOOK_SECRET_SANCTIONS_"):].lower(): v for k, v in os.environ.items() if k.startswith("WEBHOOK_SECRET_SANCTIONS_") and v})
    webhook_secrets: dict = field(default_factory=lambda: {
        "sanctions-list-updated": os.environ.get("WEBHOOK_SECRET_SANCTIONS", "dev-secret-sanctions"),
        "vendor-portal": os.environ.get("WEBHOOK_SECRET_PORTAL", "dev-secret-portal")})
    # Dev tokens -> (user, role). Replace with OIDC at the gateway in production (plan §8.4).
    dev_auth: bool = field(default_factory=lambda: os.environ.get("VRO_DEV_AUTH", "1") == "1")

    def __post_init__(self) -> None:
        if is_production(self.app_env):
            self.job_mode = "queue"
            self.policy_governance = "enforced"
        self.policy_governance = self.policy_governance or "demo"
        if self.app_env in ("prod", "production"):
            self.llm_governance = "enforced"
        self.llm_governance = self.llm_governance or "demo"
        self.job_mode = self.job_mode or "inline"
        if self.job_mode not in ("inline", "queue"):
            raise ValueError(f"VRO_JOB_MODE must be inline or queue, not {self.job_mode!r}")
        if self.job_embedded_workers < 0:
            self.job_embedded_workers = 0 if is_production(self.app_env) else self.job_workers
        self.platform_tenant = self.platform_tenant or ("t_demo" if self.app_env in LOCAL_ENVS else "")
        self.sanctions_profile = self.sanctions_profile or ("demo" if self.app_env in LOCAL_ENVS else "approved")
        defaults = {"ollama": ("llama3.2:3b", "llama3.1:8b", "qwen2.5:14b"),
                    "google": ("gemini-2.0-flash", "gemini-2.0-flash", "gemini-2.5-pro"),
                    "openai": ("gpt-4o-mini", "gpt-4o-mini", "gpt-4o"),
                    "anthropic": ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5")}.get(self.llm_provider.lower(), ("rules-1",) * 3)
        self.llm_model_small = self.llm_model_small or defaults[0]
        self.llm_model_mid = self.llm_model_mid or defaults[1]
        self.llm_model_large = self.llm_model_large or defaults[2]

    def pdf_cfg(self) -> dict:
        return {"ocr": self.pdf_ocr, "langs": self.ocr_langs, "dpi": self.pdf_ocr_dpi, "ocr_max_pages": self.pdf_ocr_max_pages,
                "timeout": self.pdf_timeout_s, "mem_mb": self.pdf_mem_mb}
