"""Opt-in, low-cost live authentication check for the configured LLM brain.

Run with RUN_LLM_KEY_CHECK=1. Auto-detects the active provider the same way
the backend does at runtime (llm_provider.resolve()), lists the provider's
models over the same OpenAI-compatible endpoint the engine talks to, and
prints which brain is wired in. It does not generate text or print the
credential.

The Groq-only version of this check (test_groq_api_key.py) used the Groq
SDK's models.list(); this one is provider-agnostic — one GET to
{base_url}/models with the Bearer key, the same shape every
OpenAI-compatible provider answers.
"""
import os

import httpx
import pytest

import llm_provider
from config import settings


def test_llm_key_authenticates_and_lists_models():
    if os.getenv("RUN_LLM_KEY_CHECK") != "1":
        pytest.skip("Set RUN_LLM_KEY_CHECK=1 to make the live LLM key check")
    provider = llm_provider.resolve()
    if not provider["api_key"].strip():
        pytest.fail(
            "No LLM API key found in the environment (ZAI_API_KEY / GROQ_API_KEY / "
            "OPENROUTER_API_KEY / OPENAI_API_KEY, or LLM_API_KEY + LLM_BASE_URL)"
        )

    try:
        response = httpx.get(
            provider["base_url"].rstrip("/") + "/models",
            headers={"Authorization": f"Bearer {provider['api_key']}"},
            timeout=15.0,
        )
    except Exception as exc:
        pytest.fail(f"LLM key check failed ({type(exc).__name__}); credential was not displayed")

    if response.status_code != 200:
        pytest.fail(
            f"LLM key check failed: HTTP {response.status_code} from "
            f"{provider['name']} (credential was not displayed)"
        )
    assert response.json().get("data") is not None
