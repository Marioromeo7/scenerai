"""Pluggable LLM brain — resolves which OpenAI-compatible provider the
engine talks to, from environment configuration alone.

Why this module exists: the engine was hard-wired to Groq, and Groq has
already decommissioned the app's entire model roster TWICE (first the
llama-3.1/3.3 + gemma2 + mixtral generation, then qwen/qwen3.6-27b on
2026-09-14) — each time every deployed turn started failing until code was
rewritten against whatever the new roster happened to be. The fix is not
picking a better single vendor; it's making the brain a config decision:

    ZAI_API_KEY          -> Z.ai GLM        (glm-5.4 / glm-5.3-flash / glm-4.6)
    OPENROUTER_API_KEY   -> OpenRouter      (z-ai/glm-5.3-flash / ...)
    GROQ_API_KEY         -> Groq            (openai/gpt-oss-20b / ..., legacy)
    OPENAI_API_KEY       -> OpenAI          (gpt-4o-mini / ...)
    LLM_API_KEY + LLM_BASE_URL + LLM_DEFAULT_MODEL -> any OpenAI-compatible endpoint

Auto-detection order is zai -> openrouter -> groq -> openai (the first key
present wins), so adding a Z.ai key is all it takes to swap the brain in
production — no code change, no redeploy beyond the env edit. LLM_PROVIDER
pins a provider explicitly when several keys coexist.

Every provider here speaks the OpenAI chat-completions wire format, which
engine/call.py's httpx client speaks directly — no vendor SDK anywhere.

Model IDs are real, current catalogue entries, verified against each
provider's published docs (Z.ai pricing/docs pages, OpenRouter model pages,
Groq console) at time of writing; LLM_DEFAULT_MODEL exists as the escape
hatch for anything that retires between releases.
"""
import logging

from config import settings

logger = logging.getLogger(__name__)

# ── Per-provider catalogues ─────────────────────────────────────
# Z.ai (docs.z.ai — OpenAI-compatible base_url confirmed in their OpenAI-SDK
# guide; prices/docs list GLM-5.4 flagship, GLM-5.3-Flash, GLM-4.6 as current).
ZAI_MODELS = {
    "glm-5.4":       "GLM-5.4 — flagship quality",
    "glm-5.3-flash": "GLM-5.3 Flash — fastest",
    "glm-4.6":       "GLM-4.6 — balanced",
}
# Groq's current live roster per console.groq.com/docs/models; the old
# qwen/qwen3.6-27b entry was retired 2026-09-14 and is replaced by 3.8.
GROQ_MODELS = {
    "openai/gpt-oss-20b":  "GPT-OSS 20B — fastest",
    "openai/gpt-oss-120b": "GPT-OSS 120B — best quality",
    "qwen/qwen3.8-27b":    "Qwen 3.8 27B — balanced",
}
# OpenRouter slugs use the vendor/model convention (verified live on
# openrouter.ai model pages); 'auto' lets OpenRouter route per prompt.
OPENROUTER_MODELS = {
    "z-ai/glm-5.3-flash": "GLM-5.3 Flash — fastest",
    "z-ai/glm-4.6":       "GLM-4.6 — balanced",
    "openrouter/auto":     "OpenRouter Auto — best fit per prompt",
}
OPENAI_MODELS = {
    "gpt-4o-mini":  "GPT-4o mini — fastest",
    "gpt-4.1-mini": "GPT-4.1 mini — best quality",
}

_CATALOG = {
    "zai": {
        "base_url": "https://api.z.ai/api/paas/v4/",
        "key_field": "zai_api_key",
        "models": ZAI_MODELS,
        "default_model": "glm-5.3-flash",
        "metadata_model": "glm-5.3-flash",
        # Z.ai's paid tiers carry generous rate limits; the Groq-tier 8000
        # TPM figure would strangle GLM for no reason. 0 = gate disabled,
        # overridable with LLM_TPM_LIMIT for any provider.
        "tpm_limit": 0,
    },
    "groq": {
        "base_url": "https://api.groq.com/openai/v1/",
        "key_field": "groq_api_key",
        "models": GROQ_MODELS,
        "default_model": "openai/gpt-oss-20b",
        "metadata_model": "openai/gpt-oss-120b",
        # Re-measured 2026-08-18 off Groq's x-ratelimit-limit-tokens header
        # (see rate_limiter.py); still the right default for that tier.
        "tpm_limit": 8000,
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1/",
        "key_field": "openrouter_api_key",
        "models": OPENROUTER_MODELS,
        "default_model": "z-ai/glm-5.3-flash",
        "metadata_model": "z-ai/glm-5.3-flash",
        "tpm_limit": 0,
    },
    "openai": {
        "base_url": "https://api.openai.com/v1/",
        "key_field": "openai_api_key",
        "models": OPENAI_MODELS,
        "default_model": "gpt-4o-mini",
        "metadata_model": "gpt-4o-mini",
        "tpm_limit": 0,
    },
}

# Auto-detection priority: a Z.ai key appearing in the environment signals
# an intentional brain swap, so it outranks the legacy Groq key.
_AUTODETECT_ORDER = ("zai", "openrouter", "groq", "openai")

_resolved: dict | None = None


def _ensure_trailing_slash(url: str) -> str:
    return url if url.endswith("/") else url + "/"


def resolve() -> dict:
    """Returns the active provider config:
    {name, api_key, base_url, models, default_model, metadata_model, tpm_limit}.
    Cached — env config is fixed for the life of a process."""
    global _resolved
    if _resolved is not None:
        return _resolved

    explicit = (settings.llm_provider or "").strip().lower()

    # 1. Custom OpenAI-compatible endpoint — beats everything when set.
    if not explicit and settings.llm_api_key and settings.llm_base_url:
        model = settings.llm_default_model or "custom-model"
        logger.info("LLM brain: custom endpoint (%s), model %s", settings.llm_base_url, model)
        _resolved = {
            "name": "custom",
            "api_key": settings.llm_api_key,
            "base_url": _ensure_trailing_slash(settings.llm_base_url),
            "models": {model: model},
            "default_model": model,
            "metadata_model": model,
            "tpm_limit": settings.llm_tpm_limit,
        }
        return _resolved

    # 2. Explicit LLM_PROVIDER pins one provider.
    if explicit:
        if explicit not in _CATALOG:
            raise RuntimeError(
                f"LLM_PROVIDER={explicit!r} is unknown. "
                f"Valid: {', '.join(sorted(_CATALOG))}."
            )
        cfg = dict(_CATALOG[explicit])
        key = settings.llm_api_key or getattr(settings, cfg["key_field"])
        cfg["name"], cfg["api_key"] = explicit, key
        cfg["base_url"] = _ensure_trailing_slash(cfg["base_url"])
        cfg["tpm_limit"] = settings.llm_tpm_limit or cfg["tpm_limit"]
        if not key:
            logger.warning("LLM_PROVIDER=%s is set but no API key was found for it.", explicit)
        _resolved = cfg
        return _resolved

    # 3. Auto-detect: first provider key present wins.
    for name in _AUTODETECT_ORDER:
        cfg = dict(_CATALOG[name])
        key = getattr(settings, cfg["key_field"])
        if key.strip():
            cfg["name"], cfg["api_key"] = name, key
            cfg["base_url"] = _ensure_trailing_slash(cfg["base_url"])
            cfg["tpm_limit"] = settings.llm_tpm_limit or cfg["tpm_limit"]
            logger.info("LLM brain auto-detected: %s (default model %s)", name, cfg["default_model"])
            _resolved = cfg
            return _resolved

    # 4. Nothing configured — same failure mode the Groq-only build had:
    # keep the legacy Groq defaults with an empty key so the app boots and
    # every LLM call fails with a clear, honest error instead of an import
    # crash. config/main.py warn loudly about this at startup.
    cfg = dict(_CATALOG["groq"])
    cfg.update(name="groq", api_key=settings.groq_api_key, base_url=_ensure_trailing_slash(cfg["base_url"]))
    _resolved = cfg
    return _resolved


# ── Convenience accessors ──────────────────────────────────────

def provider_name() -> str:
    return resolve()["name"]


def api_key() -> str:
    return resolve()["api_key"]


def base_url() -> str:
    return resolve()["base_url"]


def engine_models() -> dict:
    return dict(resolve()["models"])


def default_model() -> str:
    return resolve()["default_model"]


def metadata_model() -> str:
    return resolve()["metadata_model"]


def tpm_limit() -> int:
    return int(resolve()["tpm_limit"])
