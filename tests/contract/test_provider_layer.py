# ==========================================================
# FILE: tests/contract/test_provider_layer.py
# PURPOSE: Contract tests for Gemini/Groq/Mock adapters, limiter, CB, cache & replay
# PART OF FLOW: Step 3 of 6 (free-tier resilience verification)
# CALLED BY: pytest
# CALLS: agentproof.providers.*
# ==========================================================

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from agentproof.providers.base import LLMProvider, LLMRequest, LLMResponse, ProviderError
from agentproof.providers.cache import ResponseCache
from agentproof.providers.gemini import GeminiProvider
from agentproof.providers.groq import GroqProvider
from agentproof.providers.limiter import TokenBucketLimiter
from agentproof.providers.mock import MockProvider
from agentproof.providers.replay import CassetteStore
from agentproof.providers.resilience import (
    CircuitBreaker,
    ProviderGateway,
    compute_backoff_delay,
)


class _CountingFailingProvider(LLMProvider):
    def __init__(self, name: str, default_model: str, fail_with: ProviderError | None = None) -> None:
        self.name = name
        self.default_model = default_model
        self.fail_with = fail_with
        self.calls = 0

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return LLMResponse(
            text=f"ok from {self.name}",
            provider=self.name,
            model=request.model or self.default_model,
            input_tokens=10,
            output_tokens=5,
        )


@pytest.mark.contract
async def test_token_bucket_waits_when_rpm_or_tpm_exhausted() -> None:
    now = [0.0]
    slept: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        slept.append(sec)
        now[0] += sec

    limiter = TokenBucketLimiter(rpm=2, tpm=500, clock=lambda: now[0], sleep_fn=_fake_sleep)
    assert await limiter.acquire(100) == 0.0
    assert await limiter.acquire(100) == 0.0
    # 3rd call must wait ~30 seconds for 1 RPM token at 2 RPM
    waited = await limiter.acquire(100)
    assert waited >= 29.0
    assert slept


@pytest.mark.contract
def test_circuit_breaker_state_transitions() -> None:
    now = [0.0]
    cb = CircuitBreaker(failure_threshold=2, recovery_timeout_sec=10.0, half_open_successes=2, clock=lambda: now[0])
    assert cb.state == "closed"
    assert cb.allow_request() is True

    cb.record_failure()
    assert cb.state == "closed"
    cb.record_failure()
    assert cb.state == "open"
    assert cb.allow_request() is False

    now[0] += 11.0
    assert cb.allow_request() is True
    assert cb.state == "half_open"

    cb.record_success()
    assert cb.state == "half_open"
    cb.record_success()
    assert cb.state == "closed"


@pytest.mark.contract
def test_exponential_backoff_with_jitter() -> None:
    d1 = compute_backoff_delay(1, base_delay=0.5, max_delay=8.0, jitter_ratio=0.0)
    d2 = compute_backoff_delay(2, base_delay=0.5, max_delay=8.0, jitter_ratio=0.0)
    d3 = compute_backoff_delay(3, base_delay=0.5, max_delay=8.0, jitter_ratio=0.0)
    d_cap = compute_backoff_delay(10, base_delay=0.5, max_delay=8.0, jitter_ratio=0.0)
    assert (d1, d2, d3, d_cap) == (0.5, 1.0, 2.0, 8.0)

    dj = compute_backoff_delay(2, base_delay=1.0, max_delay=8.0, jitter_ratio=0.25)
    assert 1.5 <= dj <= 2.5


@pytest.mark.contract
async def test_gateway_fallback_chain_and_sqlite_cache_zero_calls(tmp_path: Path) -> None:
    async def _no_sleep(_sec: float) -> None:
        return None

    groq_down = _CountingFailingProvider(
        "groq", "groq/llama-3.3-70b-versatile", ProviderError("429", "groq", 429, True)
    )
    gemini_down = _CountingFailingProvider(
        "gemini", "gemini/gemini-2.5-flash", ProviderError("503", "gemini", 503, True)
    )
    mock_ok = MockProvider()
    cache = ResponseCache(backend="sqlite", sqlite_path=str(tmp_path / "cache.db"))
    cassette = CassetteStore(tmp_path / "cassette.json")

    gw = ProviderGateway(
        providers={"groq": groq_down, "gemini": gemini_down, "mock": mock_ok},
        cache=cache,
        cassette=cassette,
        mode="live",
        sleep_fn=_no_sleep,
    )

    # First call: Groq fails (3 retries) -> Gemini fails (3 retries) -> Mock succeeds!
    req = LLMRequest(prompt="Check order ORD-101", metadata={"mock_reply": "Shipped!"})
    r1 = await gw.generate(req)
    assert r1.provider == "mock"
    assert r1.fallback_triggered is True
    assert r1.text == "Shipped!"
    assert groq_down.calls == 3
    assert gemini_down.calls == 3

    # Save cassette & test replay mode -> ZERO calls to any provider
    cassette.save()
    gw_replay = ProviderGateway(
        providers={"groq": groq_down, "gemini": gemini_down, "mock": mock_ok},
        cache=ResponseCache(backend="memory"),
        cassette=CassetteStore(tmp_path / "cassette.json"),
        mode="replay",
        sleep_fn=_no_sleep,
    )
    r_replay = await gw_replay.generate(req)
    assert r_replay.replayed is True
    assert r_replay.text == "Shipped!"
    assert groq_down.calls == 3  # Unchanged!


@pytest.mark.contract
async def test_gemini_and_groq_adapters_http_contracts() -> None:
    # Gemini 200 contract test (fresh + cached + reasoning token split)
    def _gemini_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-goog-api-key") == "fake-gemini-key"
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "Hello from Gemini"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 100,
                    "cachedContentTokenCount": 40,
                    "candidatesTokenCount": 25,
                    "thoughtsTokenCount": 15,
                },
            },
        )

    gemini = GeminiProvider(api_key="fake-gemini-key", transport=httpx.MockTransport(_gemini_handler))
    gresp = await gemini.generate(LLMRequest(prompt="hi", system_prompt="sys", json_mode=True))
    assert gresp.text == "Hello from Gemini"
    assert (gresp.input_tokens, gresp.cached_input_tokens, gresp.output_tokens, gresp.reasoning_tokens) == (60, 40, 25, 15)

    # Gemini missing key -> non-retryable 401
    with pytest.raises(ProviderError) as exc_info:
        await GeminiProvider(api_key="").generate(LLMRequest(prompt="hi"))
    assert exc_info.value.retryable is False

    # Groq 429 -> retryable ProviderError
    groq_429 = GroqProvider(
        api_key="fake-groq-key",
        transport=httpx.MockTransport(lambda _r: httpx.Response(429, text="rate limited")),
    )
    with pytest.raises(ProviderError) as g_exc:
        await groq_429.generate(LLMRequest(prompt="hi"))
    assert g_exc.value.retryable is True and g_exc.value.status_code == 429

    # Groq 200 contract test
    def _groq_ok(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer fake-groq-key"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Hello from Groq"}}],
                "usage": {
                    "prompt_tokens": 80,
                    "completion_tokens": 20,
                    "prompt_tokens_details": {"cached_tokens": 30},
                },
            },
        )

    groq = GroqProvider(api_key="fake-groq-key", transport=httpx.MockTransport(_groq_ok))
    qresp = await groq.generate(LLMRequest(prompt="hi", system_prompt="sys", json_mode=True))
    assert qresp.text == "Hello from Groq"
    assert (qresp.input_tokens, qresp.cached_input_tokens, qresp.output_tokens) == (50, 30, 20)
