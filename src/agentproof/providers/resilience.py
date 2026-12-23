# ==========================================================
# FILE: src/agentproof/providers/resilience.py
# PURPOSE: Backoff+jitter retry, circuit breaker, cache, replay & fallback gateway
# PART OF FLOW: Step 3 of 6 (single resilient entry point for all LLM calls)
# CALLED BY: agent/support_agent.py, evals/judges.py, guardrails/classifier.py
# CALLS: base, cache, limiter, replay
# ==========================================================

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from dataclasses import replace

from agentproof.config import ProvidersConfig, load_providers_config
from agentproof.providers.base import LLMProvider, LLMRequest, LLMResponse, ProviderError
from agentproof.providers.cache import ResponseCache
from agentproof.providers.limiter import TokenBucketLimiter
from agentproof.providers.replay import CassetteStore


def compute_backoff_delay(
    attempt: int,
    base_delay: float = 0.5,
    max_delay: float = 8.0,
    jitter_ratio: float = 0.25,
    rng: random.Random | None = None,
) -> float:
    # WHAT: Calculates exponential backoff delay with random jitter for retry `attempt`.
    # WHY: [FREE-TIER] Prevents 10 workers from slamming Groq/Gemini at the exact same second
    #      after a 429 ("thundering herd").
    # INPUT -> OUTPUT: attempt=2 -> ~1.0s (+/-25% jitter).
    raw = min(max_delay, base_delay * (2 ** max(0, attempt - 1)))
    if jitter_ratio <= 0:
        return raw
    generator = rng or random
    factor = 1.0 + generator.uniform(-jitter_ratio, jitter_ratio)
    return max(0.0, raw * factor)


# Circuit breaker = safety switch that stops calling a failing API after N errors
# so requests immediately fail over (closed -> open -> half_open -> closed).
class CircuitBreaker:
    # WHAT: Tracks consecutive provider failures and skips unhealthy vendors fast.
    # WHY: [FREE-TIER] If Groq is returning 503s, skip waiting on timeouts and jump to Gemini!
    # INPUT -> OUTPUT: allow_request() -> bool; record_success()/record_failure().
    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout_sec: float = 30.0,
        half_open_successes: int = 2,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_timeout_sec = recovery_timeout_sec
        self.half_open_successes = half_open_successes
        self._clock = clock

        self.state: str = "closed"
        self._consecutive_failures = 0
        self._half_open_ok = 0
        self._opened_at: float = 0.0

    def allow_request(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open":
            if (self._clock() - self._opened_at) >= self.recovery_timeout_sec:
                self.state = "half_open"
                self._half_open_ok = 0
                return True
            return False
        # half_open allows probe requests
        return True

    def record_success(self) -> None:
        if self.state == "half_open":
            self._half_open_ok += 1
            if self._half_open_ok >= self.half_open_successes:
                self.state = "closed"
                self._consecutive_failures = 0
        else:
            self._consecutive_failures = 0

    def record_failure(self) -> None:
        self._consecutive_failures += 1
        if self.state == "half_open" or self._consecutive_failures >= self.failure_threshold:
            self.state = "open"
            self._opened_at = self._clock()


class ProviderGateway:
    # WHAT: Resilient multi-provider router wrapping every LLM call in the system.
    # WHY: [FLOW][FREE-TIER] Enforces exact pipeline:
    #      Replay Cassette -> Response Cache -> Token Bucket -> Retry -> Circuit Breaker -> Fallback.
    # INPUT -> OUTPUT: await generate(request, preferred_provider) -> LLMResponse.
    def __init__(
        self,
        providers: dict[str, LLMProvider],
        config: ProvidersConfig | None = None,
        cache: ResponseCache | None = None,
        cassette: CassetteStore | None = None,
        mode: str = "replay",
        sleep_fn: Callable[[float], asyncio.Future] | None = None,
    ) -> None:
        self.providers = providers
        self.config = config or load_providers_config()
        self.cache = cache
        self.cassette = cassette
        self.mode = mode
        self._sleep = sleep_fn or asyncio.sleep

        # Create independent token buckets and circuit breakers per provider
        self.limiters: dict[str, TokenBucketLimiter] = {}
        self.breakers: dict[str, CircuitBreaker] = {}
        for name, limit in self.config.providers.items():
            self.limiters[name] = TokenBucketLimiter(rpm=limit.rpm, tpm=limit.tpm)
            self.breakers[name] = CircuitBreaker(
                failure_threshold=self.config.circuit_breaker.failure_threshold,
                recovery_timeout_sec=self.config.circuit_breaker.recovery_timeout_sec,
                half_open_successes=self.config.circuit_breaker.half_open_successes,
            )

    def _ordered_chain(self, preferred_provider: str | None) -> list[str]:
        chain = list(self.config.fallback_order)
        if preferred_provider and preferred_provider in self.providers:
            chain = [preferred_provider] + [p for p in chain if p != preferred_provider]
        return [p for p in chain if p in self.providers]

    async def generate(
        self, request: LLMRequest, preferred_provider: str | None = None
    ) -> LLMResponse:
        # Step 1: In pure mock mode, skip network entirely and return MockProvider directly.
        if self.mode == "mock" and "mock" in self.providers:
            mock_p = self.providers["mock"]
            model = request.model or mock_p.default_model
            key = request.cache_key(model)
            if self.cache is not None and self.config.cache.enabled:
                cached = self.cache.get(key)
                if cached is not None:
                    return cached
            resp = await mock_p.generate(replace(request, model=model))
            if self.cache is not None and self.config.cache.enabled:
                self.cache.set(key, resp)
            return resp

        chain = self._ordered_chain(preferred_provider)
        requested = preferred_provider or (chain[0] if chain else "mock")
        last_error: Exception | None = None

        # [FREE-TIER] In replay mode, check ALL cassette keys first (requested + fallback models)
        # so PR CI never accidentally calls live Groq/Gemini APIs on a fallback cassette!
        if self.mode == "replay" and self.cassette is not None:
            for idx, pname in enumerate(chain):
                provider = self.providers[pname]
                resolved_model = (
                    request.model
                    if request.model and request.model.startswith(f"{pname}/")
                    else provider.default_model
                )
                replayed = self.cassette.get(request.cache_key(resolved_model))
                if replayed is not None:
                    return replace(
                        replayed,
                        fallback_triggered=(idx > 0 or replayed.fallback_triggered),
                        requested_provider=requested,
                    )
            # No cassette hit in replay mode: stay 100% offline via MockProvider if available.
            if "mock" in self.providers:
                mock_p = self.providers["mock"]
                resp = await mock_p.generate(replace(request, model=mock_p.default_model))
                return replace(resp, fallback_triggered=True, requested_provider=requested)

        # Step 2: Try each provider in fallback order (Groq -> Gemini -> Mock).
        for idx, pname in enumerate(chain):
            provider = self.providers[pname]
            # Use requested model only if it matches this provider; otherwise use provider default.
            resolved_model = (
                request.model
                if request.model and request.model.startswith(f"{pname}/")
                else provider.default_model
            )
            key = request.cache_key(resolved_model)

            # Step 2a: Response cache check (0 API calls on reruns!).
            if self.cache is not None and self.config.cache.enabled:
                cached = self.cache.get(key)
                if cached is not None:
                    return replace(
                        cached,
                        fallback_triggered=(idx > 0),
                        requested_provider=requested,
                    )

            # Step 2c: Circuit breaker fast-fail skips broken vendors instantly.
            breaker = self.breakers.get(pname)
            if breaker is not None and not breaker.allow_request():
                last_error = ProviderError(
                    f"Circuit breaker OPEN for '{pname}'.", provider=pname, retryable=True
                )
                continue

            # Step 2d: Retry loop with token bucket + exponential backoff + jitter.
            est_tokens = max(50, len(request.prompt) // 3 + request.max_tokens // 2)
            limiter = self.limiters.get(pname)
            max_attempts = self.config.retry.max_attempts

            for attempt in range(1, max_attempts + 1):
                try:
                    if limiter is not None and pname != "mock":
                        await limiter.acquire(est_tokens)
                    resp = await provider.generate(replace(request, model=resolved_model))
                    if breaker is not None:
                        breaker.record_success()

                    final = replace(
                        resp,
                        fallback_triggered=(idx > 0),
                        requested_provider=requested,
                    )
                    if self.cache is not None and self.config.cache.enabled:
                        self.cache.set(key, final)
                    if self.cassette is not None:
                        self.cassette.record(key, final)
                    return final
                except ProviderError as exc:
                    last_error = exc
                    if breaker is not None and exc.retryable:
                        breaker.record_failure()
                    # Stop retrying immediately on non-retryable (e.g. 401 bad key)
                    if not exc.retryable or attempt >= max_attempts:
                        break
                    delay = compute_backoff_delay(
                        attempt=attempt,
                        base_delay=self.config.retry.base_delay_seconds,
                        max_delay=self.config.retry.max_delay_seconds,
                        jitter_ratio=self.config.retry.jitter_ratio,
                    )
                    await self._sleep(delay)

        raise ProviderError(
            f"All providers failed in fallback chain {chain}: {last_error}",
            provider="gateway",
            retryable=False,
        )
