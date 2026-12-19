"""
Application configuration via environment variables.
"""

import sys
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings

_INSECURE_DEFAULTS = {
    "change-me-to-a-random-secret",
}


class Settings(BaseSettings):
    # Database
    database_url: str = "postgresql+asyncpg://autoaccounting:autoaccounting@localhost:5432/autoaccounting"

    # JWT Auth
    jwt_secret: str = "change-me-to-a-random-secret"
    # Optional previous secret kept valid for verification only during rotation.
    # Set when rotating jwt_secret to avoid logging out all sessions instantly.
    jwt_secret_previous: str = ""
    jwt_algorithm: str = "HS256"
    jwt_expiry_hours: int = 8

    # Google OAuth (SSO)
    google_client_id: str | None = None
    # The first Google sign-in with this email becomes the platform admin, as
    # long as no admin exists yet. Lets a fresh database be claimed without SQL.
    bootstrap_admin_email: str = ""
    # Passwordless email sign-in for local development, standing in for Google
    # SSO. Off unless set explicitly, and also refused outside development.
    enable_dev_login: bool = False
    # Lets a signed-in person start their own space (POST /api/auth/spaces/own). Off by default.
    self_serve_spaces: bool = False
    # Polar (the firm's own plan): API token ("" = "Billing isn't set up yet"; trials still work), the webhook's
    # Standard Webhooks secret ("" = the webhook answers 503) and which Polar to use (sandbox | production).
    # Secret Manager can't hold an empty value: the literal "unset" (or "") means not set, so billing stays inert.
    polar_access_token: str = ""
    polar_webhook_secret: str = ""
    polar_server: str = "sandbox"
    # While the sandbox runs in production: the only firm ids (comma-separated) that may use billing; every other
    # firm sees "Billing isn't set up yet" and the webhook ignores its events. Clear it when switching to production.
    polar_sandbox_firms: str = ""
    # Shared with the Cloudflare Worker, which adds it as the X-AA-Origin header. With it, the Worker's
    # X-AA-Client-IP is trusted; with origin_lock too, requests without it (direct run.app calls) are refused.
    origin_secret: str = ""
    origin_lock: bool = False

    # File Storage
    upload_dir: str = "./uploads"
    max_file_size_mb: int = 50
    max_batch_size: int = 200
    # Pages per PDF. Every 2 pages is a paid reader call, so a tiny file with thousands of blank pages must not
    # be accepted (checked at upload and again before extraction).
    max_pdf_pages: int = 500
    # Source documents. Tax records must be kept >=5 years, so in production
    # this is a dedicated long-retention volume/bucket mounted here. Unset in
    # dev -> falls back to upload_dir.
    accounting_dir: str = ""

    @property
    def accounting_root(self) -> str:
        """Filesystem root for documents (long retention).
        Falls back to upload_dir so dev keeps a single local tree."""
        return self.accounting_dir or self.upload_dir

    # Security: CORS
    # Accepts a single origin or a comma-separated list of origins.
    frontend_url: str = "http://localhost:3000"
    # Verification / reset emails: "" = off (password sign-up and reset hidden), "console" = log them (dev only).
    email_provider: str = ""
    email_from: str = "AutoAccounting <noreply@autoaccounting.ph>"
    # Amazon SES (EMAIL_PROVIDER=ses); the same account SnagStock uses.
    aws_region: str = "ap-southeast-2"
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""

    # Client email: the shared secret the Cloudflare Worker sends on inbound mail and cron ticks ("" = those
    # routes answer 503), and the domain firms' addresses live on.
    inbound_secret: str = ""
    mail_domain: str = "autoaccounting.ph"
    # authserv-id of the receiving server whose Authentication-Results (DMARC) we trust.
    mail_authserv_id: str = "mx.cloudflare.net"

    @property
    def public_app_url(self) -> str:
        """Where public links (Pay Now) point: the first allowed origin."""
        origins = self.allowed_origins
        return origins[0] if origins else ""

    @property
    def allowed_origins(self) -> list[str]:
        """Parse frontend_url into a list of origins, stripping trailing slashes and whitespace."""
        return [o.strip().rstrip("/") for o in self.frontend_url.split(",") if o.strip()]

    # Environment
    environment: str = "development"

    # Logging
    log_level: str = "INFO"

    # Database SSL (set to "require" in production)
    database_ssl_mode: str = "disable"
    # CA bundle used to verify the DB server certificate + hostname when SSL is
    # "require". Empty = encrypt without verifying.
    database_ssl_root_cert: str = ""

    # Connection pooler in front of Postgres: "auto" | "transaction" | "none".
    # "auto" = transaction mode when DATABASE_URL targets port 6543 (the
    # PgBouncer/Supavisor transaction-mode convention), otherwise none.
    database_pooler: str = "auto"

    # Gemini
    gemini_api_key: str = ""
    # Model + thinking level for document extraction (Gemini 3 takes a level,
    # not a thinking budget).
    accounting_gemini_model: str = "gemini-3.8-flash"
    accounting_gemini_thinking_level: str = "low"
    # Who reads documents: "gemini" or "qwen" (OpenAI-compatible, OpenRouter by default; vision model required).
    # The Qwen reader reuses the assistant's base URL / key unless its own are set.
    accounting_reader: str = "gemini"
    accounting_reader_model: str = "qwen/qwen3.7-flash"
    accounting_reader_base_url: str = ""
    accounting_reader_api_key: str = ""
    accounting_reader_max_output_tokens: int = 16384
    accounting_reader_timeout_seconds: float = 180
    accounting_reader_pages_per_chunk: int = 2  # Qwen only: pages per call
    accounting_reader_parallel: int = 8  # Qwen only: calls in flight per file
    extract_builder_model: str = ""  # Extract tab format building; empty = the reader model
    extract_builder_thinking: str = "high"  # low / medium / high; anything else counts as high
    extract_builder_timeout_seconds: float = 300
    # Firm assistant only: native Ollama locally, OpenAI-compatible hosted Qwen later.
    assistant_llm_provider: Literal["ollama", "openai"] = "ollama"
    assistant_llm_base_url: str = "http://host.docker.internal:11434"
    assistant_llm_model: str = "qwen3:4b-instruct"
    assistant_llm_api_key: str = ""
    assistant_llm_timeout_seconds: float = Field(default=90, gt=0)
    assistant_llm_think: bool = False
    assistant_llm_keep_alive: str = "30m"
    assistant_llm_num_ctx: int = Field(default=16384, ge=1024)
    assistant_llm_max_output_tokens: int = Field(default=1024, ge=1)
    assistant_turn_seconds: float = Field(default=180, gt=0)
    assistant_max_steps: int = Field(default=5, ge=1)
    assistant_max_calls_per_step: int = Field(default=3, ge=1)
    assistant_firm_daily_tokens: int = Field(default=3_000_000, ge=0)
    assistant_user_daily_tokens: int = Field(default=600_000, ge=0)
    assistant_platform_daily_tokens: int = Field(default=20_000_000, ge=0)
    assistant_context_chars: int = Field(default=48000, ge=0)
    assistant_observation_chars: int = Field(default=6000, ge=200)
    assistant_history_turns: int = Field(default=12, ge=0)
    assistant_history_chars: int = Field(default=800, ge=1)
    assistant_history_budget_chars: int = Field(default=4000, ge=0)
    assistant_answer_chars: int = Field(default=4000, ge=100)

    # Gemini API rate limits (requests per minute).
    # Per-user RPM is a hard ceiling. The platform-wide global RPM is *dynamic*:
    # it scales with the number of users active in the last 60s as
    #   target = active_users * gemini_user_rpm_limit
    # then clamped to [floor, ceiling]. Ceiling protects the shared Gemini quota;
    # floor keeps a sane minimum when 0-1 users are active.
    gemini_user_rpm_limit: int = 50
    gemini_global_rpm_floor: int = 30
    gemini_global_rpm_ceiling: int = 5000

    # Gemini prompt context caching (reuses the extraction prompt across calls).
    # Falls back gracefully to inline prompt if model/SDK doesn't support caching
    # or the prompt is below the model's minimum cacheable token count.
    gemini_enable_prompt_cache: bool = True
    gemini_prompt_cache_ttl_seconds: int = 3600

    model_config = {"env_file": ".env", "extra": "ignore"}

    @field_validator("polar_access_token", "polar_webhook_secret", mode="before")
    @classmethod
    def _unset_is_empty(cls, value):
        if isinstance(value, str) and value.strip().lower() in ("", "unset"):
            return ""
        return value


settings = Settings()


def validate_secrets_at_startup() -> None:
    """Refuse to start in production with default/insecure secrets."""
    if settings.polar_server not in ("sandbox", "production"):
        print("SECURITY ERROR: POLAR_SERVER must be sandbox or production", file=sys.stderr)
        sys.exit(1)
    if settings.environment == "development":
        return
    errors: list[str] = []
    if settings.jwt_secret in _INSECURE_DEFAULTS or len(settings.jwt_secret) < 32:
        errors.append("JWT_SECRET must be set to a random value (>= 32 chars) in production")
    if settings.jwt_secret_previous and (
        settings.jwt_secret_previous in _INSECURE_DEFAULTS or len(settings.jwt_secret_previous) < 32
    ):
        errors.append("JWT_SECRET_PREVIOUS must be a random value (>= 32 chars) when set in production")
    if not settings.gemini_api_key or settings.gemini_api_key == "your-gemini-api-key-here":
        errors.append("GEMINI_API_KEY must be set to a valid API key")
    if not settings.google_client_id:
        errors.append("GOOGLE_CLIENT_ID must be set in production")
    if settings.origin_lock and not settings.origin_secret:
        errors.append("ORIGIN_LOCK needs ORIGIN_SECRET")
    if settings.origin_secret and len(settings.origin_secret) < 32:
        errors.append("ORIGIN_SECRET must be a random value (>= 32 chars) when set")
    if settings.inbound_secret and len(settings.inbound_secret) < 32:
        errors.append("INBOUND_SECRET must be a random value (>= 32 chars) when set")
    if settings.enable_dev_login:
        errors.append("ENABLE_DEV_LOGIN must not be set outside development")
    if errors:
        for e in errors:
            print(f"SECURITY ERROR: {e}", file=sys.stderr)
        sys.exit(1)
