import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from pydantic_settings import BaseSettings
from pydantic import field_validator
from typing import List

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://scenarai:changeme@localhost:5432/scenarai"
    redis_url:    str = "redis://localhost:6379/0"
    jwt_secret:   str = "dev_secret"
    jwt_algorithm: str = "HS256"
    # Short-lived on purpose -- a stolen access token that can't be
    # individually revoked (stateless JWT) should only be dangerous for a
    # bounded window. Session continuity now comes from the separately
    # revocable refresh token below, not from a long-lived access token.
    jwt_expire_minutes: int = 30
    refresh_token_expire_days: int = 30
    groq_api_key: str = ""
    # Pluggable LLM brain (see llm_provider.py). Any OpenAI-compatible
    # provider works; the active one is auto-detected from whichever key is
    # present, in this priority: zai -> openrouter -> groq -> openai, unless
    # LLM_PROVIDER pins one explicitly. Custom endpoints use llm_api_key +
    # llm_base_url (+ llm_default_model) and take precedence over auto-detect.
    zai_api_key:        str = ""   # ZAI_API_KEY — Z.ai GLM (https://api.z.ai)
    openrouter_api_key: str = ""   # OPENROUTER_API_KEY — OpenRouter
    openai_api_key:     str = ""   # OPENAI_API_KEY — OpenAI
    llm_provider:       str = ""   # LLM_PROVIDER — force zai|groq|openrouter|openai
    llm_api_key:        str = ""   # LLM_API_KEY — custom provider key
    llm_base_url:       str = ""   # LLM_BASE_URL — custom OpenAI-compatible endpoint
    llm_default_model:  str = ""   # LLM_DEFAULT_MODEL — model id for custom endpoints
    llm_tpm_limit:      int = 0    # LLM_TPM_LIMIT — 0 = provider default (Groq 8000, others off)
    media_enabled: bool = False
    # Vercel portfolio deployments do not run a persistent ARQ worker. Ready
    # prefab sessions can initialize inline; background authoring jobs stay off.
    serverless_mode: bool = False
    alert_webhook_url: str = ""
    alert_webhook_format: str = "generic"

    @field_validator("redis_url", mode="before")
    @classmethod
    def normalize_redis_url(cls, value):
        """Upstash's Redis endpoints accept TLS connections only, on the
        standard 6379 port. Provider dashboards show both forms, and the
        plaintext redis:// URL copy-pastes just as easily -- but every
        command then dies with `ConnectionError: Error 16 ... Device or
        resource busy` (found live on the Vercel production deployment:
        register/login 500'd on exactly this). Auto-upgrade the scheme for
        upstash.io hosts rather than relying on the operator noticing a
        one-character difference; non-Upstash URLs pass through untouched."""
        if isinstance(value, str):
            parts = urlsplit(value)
            if parts.scheme == "redis" and (parts.hostname or "").endswith(".upstash.io"):
                return urlunsplit(("rediss", parts.netloc, parts.path, parts.query, parts.fragment))
        return value

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_postgres_url(cls, value):
        # Hosted Postgres providers commonly show a plain postgresql:// URL;
        # this service uses SQLAlchemy's asyncpg driver.
        if isinstance(value, str):
            parts = urlsplit(value)
            scheme = parts.scheme
            if scheme == "postgres":
                scheme = "postgresql+asyncpg"
            elif scheme == "postgresql":
                scheme = "postgresql+asyncpg"
            if scheme == "postgresql+asyncpg":
                # asyncpg calls its TLS option `ssl`, while providers often
                # publish libpq-style `sslmode=require` URLs.
                # Neon/libpq URLs can include channel_binding=require, which
                # asyncpg does not accept as a connection keyword. Keep TLS
                # enabled via sslmode -> ssl, and omit that unsupported hint.
                query = [("ssl" if key.lower() == "sslmode" else key, val)
                         for key, val in parse_qsl(parts.query, keep_blank_values=True)
                         if key.lower() != "channel_binding"]
                return urlunsplit((scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
        return value
    cors_origins: str = "http://localhost:3000"

    # Section 4 media pipeline (NEXT_PHASE_PLAN.md) — zero egress, S3-compatible.
    # All empty by default; storage.py.is_configured() gates on these rather
    # than failing at import time, since most of the app runs fine without them.
    r2_account_id:        str = ""
    r2_access_key_id:     str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name:       str = ""
    # Set after enabling R2.dev public access or a custom domain in the
    # Cloudflare dashboard (R2 buckets aren't publicly readable by default,
    # and the R2.dev URL's hash isn't derivable from account_id/bucket_name
    # alone) — e.g. "https://pub-xxxx.r2.dev" or "https://media.yourdomain.com".
    r2_public_base_url:   str = ""

    # Mock billing scaffolding (no real payment processor yet — see
    # models.py's UserSubscription docstring). False by default: real
    # visitors see "coming soon" until this is deliberately flipped on for
    # internal testing. Never gates on this being true to mean "a real
    # charge happened" — is_mock is always True regardless of this flag.
    mock_billing_enabled: bool = False

    # Local image-generation bridge (imagepipe/bridge_server.py) — a native
    # process outside Docker, kept resident for GPU access. See
    # docker-compose.yml's worker service for the extra_hosts entry this
    # depends on.
    image_bridge_url: str = "http://host.docker.internal:8188"
    image_bridge_timeout: float = 120.0

    @property
    def cors_origins_list(self) -> List[str]:
        return [o.strip() for o in self.cors_origins.split(",")]

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()


def _warn_on_weak_defaults(s: "Settings") -> None:
    """These fallback values exist so the app doesn't crash at import time
    when running outside Docker without a .env (e.g. a one-off script) --
    but a silent fallback to a publicly-known secret is exactly the wrong
    failure mode if .env is ever actually missing in a real deployment
    (fresh clone, CI, a misconfigured host): the app would start up fine,
    look healthy, and sign every JWT with a secret anyone can read in this
    file. A loud startup warning, not a hard crash -- this module doesn't
    know whether it's being imported for local dev/testing (where these
    fallbacks are genuinely fine) or a real deployment, so failing hard
    here risked breaking a legitimate workflow this review didn't have
    visibility into."""
    if s.jwt_secret == "dev_secret":
        logger.warning(
            "SECURITY: JWT_SECRET is not set (or is the default) -- signing tokens with a "
            "publicly-known secret. Set JWT_SECRET in .env before this reaches anyone but you."
        )
    if ":changeme@" in s.database_url:
        logger.warning(
            "SECURITY: POSTGRES password is not set (or is the default \"changeme\"). "
            "Set it in .env before this reaches anyone but you."
        )
    if s.redis_url == "redis://localhost:6379/0":
        logger.warning(
            "SECURITY: REDIS_URL has no password configured. "
            "Set it in .env before this reaches anyone but you."
        )


_warn_on_weak_defaults(settings)
