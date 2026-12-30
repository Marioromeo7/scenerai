"""OpenAI-compatible chat-completions transport for the engine.

Formerly a thin wrapper around the Groq SDK; now speaks the same wire
protocol (POST {base_url}/chat/completions, OpenAI request/response JSON)
directly over httpx so the brain can be any OpenAI-compatible provider —
Z.ai GLM, Groq, OpenRouter, OpenAI, or a custom endpoint — resolved by
llm_provider.py from environment configuration. The public surface
(client.chat.completions.create(...), init_client(), call(),
async_stream_call()) and the retry semantics are unchanged, so the engine
and its tests don't change shape; only the brain underneath does.
"""
import re
import time
import json
import asyncio
import logging
import contextvars
from types import SimpleNamespace

import httpx

import llm_provider

logger = logging.getLogger(__name__)

# Per-async-task context vars — each FastAPI request gets its own isolated client.
# asyncio.to_thread() copies the context, so engine threads also see the right client.
_client_var:       contextvars.ContextVar = contextvars.ContextVar('llm_client')
_async_client_var: contextvars.ContextVar = contextvars.ContextVar('llm_async_client')
_model_var:        contextvars.ContextVar = contextvars.ContextVar('llm_model', default=llm_provider.default_model())

SUMMARY_EVERY = 8
MAX_RAW_TURNS = 14

# Bound a single LLM call below Vercel's 300s function ceiling while leaving
# room for slow reasoning models: generous read, quick connect.
_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=240.0, write=30.0, pool=10.0)


class LLMHTTPError(RuntimeError):
    """Non-2xx from the provider. The message embeds both the status code and
    the raw body so call()'s rate-limit detection keeps working unchanged
    across providers: '429' in str(e), 'rate limit' in msg, and the
    try-again-in-Xms wait parsing all read from this string."""
    def __init__(self, status_code: int, body: str):
        self.status_code = status_code
        super().__init__(f"HTTP {status_code}: {body[:500]}")


def _completion_namespace(data: dict) -> SimpleNamespace:
    """OpenAI response JSON → the attribute shape call() expects:
    .choices[0].message.content / .choices[0].finish_reason."""
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=message.get("content")),
        finish_reason=choice.get("finish_reason"),
    )])


class _Completions:
    def __init__(self, owner):
        self._owner = owner

    def create(self, **kwargs):
        return self._owner._create_sync(**kwargs)


class _Chat:
    def __init__(self, owner):
        self.completions = _Completions(owner)


class LLMClient:
    """Sync OpenAI-compatible chat client (httpx.Client under the hood).
    Mirrors the old Groq SDK's client.chat.completions.create(...) surface
    so call() and its tests are untouched. Thread-safe for the engine's
    asyncio.to_thread() usage."""

    def __init__(self, api_key: str, base_url: str):
        self._http = httpx.Client(
            base_url=base_url, timeout=_HTTP_TIMEOUT,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        self.chat = _Chat(self)

    def _create_sync(self, *, model, messages, max_tokens, temperature, stream=False, **extra):
        if stream:
            raise RuntimeError("the sync client cannot stream — use AsyncLLMClient")
        extra_body = extra.pop("extra_body", None) or {}
        payload = {"model": model, "messages": messages,
                   "max_tokens": max_tokens, "temperature": temperature, **extra_body}
        r = self._http.post("chat/completions", json=payload)
        if r.status_code != 200:
            raise LLMHTTPError(r.status_code, r.text)
        return _completion_namespace(r.json())

    def close(self):
        self._http.close()


class _AsyncCompletions:
    def __init__(self, owner):
        self._owner = owner

    async def create(self, **kwargs):
        return await self._owner._create_async(**kwargs)


class _AsyncChat:
    def __init__(self, owner):
        self.completions = _AsyncCompletions(owner)


class AsyncLLMClient:
    """Async OpenAI-compatible client. Non-streaming calls use one
    short-lived AsyncClient per request; a streaming call owns its
    AsyncClient for the lifetime of the generator and closes it in
    finally — short-lived on purpose: serverless instances come and
    go, and per-turn clients avoid cross-request socket state."""

    def __init__(self, api_key: str, base_url: str):
        self._base_url = base_url
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self.chat = _AsyncChat(self)

    async def _create_async(self, *, model, messages, max_tokens, temperature, stream=False, **extra):
        extra_body = extra.pop("extra_body", None) or {}
        payload = {"model": model, "messages": messages,
                   "max_tokens": max_tokens, "temperature": temperature, **extra_body}
        http = httpx.AsyncClient(base_url=self._base_url, timeout=_HTTP_TIMEOUT,
                                 headers=self._headers)
        if not stream:
            try:
                r = await http.post("chat/completions", json=payload)
                if r.status_code != 200:
                    raise LLMHTTPError(r.status_code, r.text)
                return _completion_namespace(r.json())
            finally:
                await http.aclose()
        return self._stream(http, payload)

    async def _stream(self, http: httpx.AsyncClient, payload: dict):
        """SSE reader — yields chunk namespaces exposing
        .choices[0].delta.content, the exact shape the previous AsyncGroq
        client's stream produced, so async_stream_call() is unchanged."""
        try:
            async with http.stream("POST", "chat/completions", json=payload) as r:
                if r.status_code != 200:
                    body = (await r.aread()).decode("utf-8", "replace")
                    raise LLMHTTPError(r.status_code, body)
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        # Keep-alive/comment lines and provider quirks —
                        # skip rather than kill a healthy stream.
                        continue
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    content = ((choices[0].get("delta") or {}).get("content"))
                    if content:
                        yield SimpleNamespace(choices=[SimpleNamespace(
                            delta=SimpleNamespace(content=content), index=0,
                        )])
        finally:
            await http.aclose()


def init_client(api_key: str, model: str):
    """Points the engine at (api_key, model) for the calling task's context.
    The endpoint is the active provider's base_url (llm_provider.resolve()),
    so this same entry point drives any brain; same signature the Groq-only
    build had, one argument pair different underneath."""
    url = llm_provider.base_url()
    _client_var.set(LLMClient(api_key, url))
    _async_client_var.set(AsyncLLMClient(api_key, url))
    _model_var.set(model)


def _log_call(model, max_tokens, temp, latency, system, history, response):
    last_user = next((m['content'] for m in reversed(history) if m['role'] == 'user'), '')
    logger.info(
        '[LLM] model=%-28s tokens=%-4d temp=%.2f latency=%.2fs | sys="%s" → "%s"',
        model, max_tokens, temp, latency,
        system[:80].replace('\n', ' '),
        response[:80].replace('\n', ' '),
    )
    logger.debug(
        '[LLM FULL]\nSYSTEM:\n%s\n\nLAST USER:\n%s\n\nRESPONSE:\n%s',
        system, last_user, response,
    )


def _model_call_options(model):
    """Keep GPT-OSS reasoning in its separate channel, not the app reply."""
    # Groq SDK 0.11.0 predates this API field in its typed signature; extra_body
    # passes it through without requiring an SDK upgrade.
    return {
        "extra_body": {"include_reasoning": False, "reasoning_effort": "low"}
    } if model.startswith("openai/gpt-oss-") else {}


def _completion_token_limit(model, max_tokens):
    # Tiny labels/boolean extractions otherwise spend their whole output
    # budget on GPT-OSS reasoning and return no user-facing content.
    return max(max_tokens, 128) if model.startswith("openai/gpt-oss-") else max_tokens


def call(system, history, max_tokens=600, temp=0.82, retries=6):
    client = _client_var.get(None)
    model  = _model_var.get()
    if client is None:
        raise RuntimeError('Engine client not initialized. Call init_client() first.')
    for attempt in range(retries):
        try:
            t0 = time.time()
            r  = client.chat.completions.create(
                model=model,
                messages=[{'role': 'system', 'content': system}, *history],
                max_tokens=_completion_token_limit(model, max_tokens),
                temperature=temp,
                **_model_call_options(model),
            )
            latency  = round(time.time() - t0, 2)
            choice = r.choices[0]
            response = (choice.message.content or '').strip()
            if not response:
                logger.error(
                    'LLM returned empty final content (model=%s max_tokens=%d finish_reason=%s)',
                    model, _completion_token_limit(model, max_tokens), choice.finish_reason,
                )
                raise RuntimeError('LLM returned an empty response')
            _log_call(model, max_tokens, temp, latency, system, history, response)
            return response, latency
        except Exception as e:
            msg = str(e).lower()
            is_rate = (
                '429' in str(e) or
                'rate limit' in msg or
                'rate_limit_exceeded' in msg or
                'tokens per minute' in msg or
                'requests per minute' in msg
            )
            if not is_rate:
                logger.error('[LLM] call failed (non-rate): %s', e)
                raise
            wait   = 65.0
            ms_m   = re.search(r'try again in ([\d.]+)ms', str(e))
            s_m    = re.search(r'try again in ([\d.]+)s',  str(e))
            if ms_m: wait = float(ms_m.group(1)) / 1000 + 0.1
            elif s_m: wait = float(s_m.group(1)) + 0.1
            if attempt < retries - 1:
                logger.warning('[LLM] rate limit — waiting %.1fs (attempt %d/%d)', wait, attempt + 1, retries)
                time.sleep(wait)
            else:
                raise
    raise RuntimeError('call() exhausted all retries')


async def async_call(system, history, max_tokens=600, temp=0.82, retries=6):
    """Async wrapper — runs sync call() in a thread pool to avoid blocking the event loop."""
    return await asyncio.to_thread(call, system, history, max_tokens, temp, retries)


async def async_stream_call(system, history, max_tokens=600, temp=0.82, retries=6):
    """Async generator — streams tokens from Groq API using the async client.

    Retries with the same rate-limit backoff as call()/async_call(), but only
    before any token has reached the caller -- once streaming has started, a
    transparent retry would mean silently restarting mid-response, so a
    failure past that point is raised instead of retried.

    Errors are raised normally, not signaled via a sentinel value. Previously
    this yielded `None` on both success and failure and expected the caller
    to distinguish the two by breaking out of its loop either way -- but
    breaking out of an `async for` loop never resumes the generator, so the
    `raise` written to run after that yield was dead code: a Groq failure
    (rate limit, network error, anything) was silently swallowed and the
    caller treated it as a successful empty/partial response instead of an
    error, persisting a blank turn to session state as if it had completed.
    Verified live: an async generator that `yield`s then `raise`s never
    reaches the `raise` if the consumer `break`s on that yielded value."""
    async_client = _async_client_var.get(None)
    model        = _model_var.get()
    if async_client is None:
        raise RuntimeError('Engine client not initialized. Call init_client() first.')
    logger.info('[LLM STREAM] model=%-28s tokens=%-4d temp=%.2f | sys="%s"',
                model, max_tokens, temp, system[:80].replace('\n', ' '))
    t0 = time.time()
    collected = []
    yielded_any = False
    for attempt in range(retries):
        try:
            stream = await async_client.chat.completions.create(
                model=model,
                messages=[{'role': 'system', 'content': system}, *history],
                max_tokens=_completion_token_limit(model, max_tokens),
                temperature=temp,
                stream=True,
                **_model_call_options(model),
            )
            async for chunk in stream:
                delta = chunk.choices[0].delta.content
                if delta:
                    collected.append(delta)
                    yielded_any = True
                    yield delta
            response = ''.join(collected)
            if not response.strip():
                raise RuntimeError('LLM returned an empty streamed response')
            latency  = round(time.time() - t0, 2)
            logger.info('[LLM STREAM] done — latency=%.2fs tokens_out=%d | → "%s"',
                        latency, len(collected), response[:80].replace('\n', ' '))
            logger.debug('[LLM STREAM FULL]\nRESPONSE:\n%s', response)
            return
        except Exception as e:
            logger.error('[LLM STREAM] failed after %.2fs (attempt %d/%d): %s',
                        time.time() - t0, attempt + 1, retries, e)
            if yielded_any:
                raise
            msg = str(e).lower()
            is_rate = (
                '429' in str(e) or
                'rate limit' in msg or
                'rate_limit_exceeded' in msg or
                'tokens per minute' in msg or
                'requests per minute' in msg
            )
            if not is_rate or attempt == retries - 1:
                raise
            wait  = 65.0
            ms_m  = re.search(r'try again in ([\d.]+)ms', str(e))
            s_m   = re.search(r'try again in ([\d.]+)s',  str(e))
            if ms_m: wait = float(ms_m.group(1)) / 1000 + 0.1
            elif s_m: wait = float(s_m.group(1)) + 0.1
            logger.warning('[LLM STREAM] rate limit — waiting %.1fs (attempt %d/%d)', wait, attempt + 1, retries)
            await asyncio.sleep(wait)
