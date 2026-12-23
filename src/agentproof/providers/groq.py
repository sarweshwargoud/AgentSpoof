# ==========================================================
# FILE: src/agentproof/providers/groq.py
# PURPOSE: Groq Cloud free-tier adapter (llama-3.3-70b-versatile / llama-3.1-8b-instant)
# PART OF FLOW: Step 3 of 6 (fast primary free-tier LLM over REST via httpx)
# CALLED BY: ProviderGateway
# CALLS: httpx
# ==========================================================

from __future__ import annotations

import time

import httpx

from agentproof.providers.base import LLMProvider, LLMRequest, LLMResponse, ProviderError


class GroqProvider(LLMProvider):
    # WHAT: Calls Groq's OpenAI-compatible chat completions REST endpoint.
    # WHY: Groq 8b/70b free tier is fast for live support replies, judging, and injection checks.
    # INPUT -> OUTPUT: LLMRequest -> LLMResponse (or retryable ProviderError on 429/5xx).
    name = "groq"

    def __init__(
        self,
        api_key: str,
        default_model: str = "groq/llama-3.3-70b-versatile",
        timeout_seconds: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self.default_model = default_model
        self._timeout = timeout_seconds
        self._transport = transport

    async def generate(self, request: LLMRequest) -> LLMResponse:
        # Step 1: Fail fast (non-retryable) if key is missing.
        if not self._api_key:
            raise ProviderError(
                "GROQ_API_KEY is not set.", provider=self.name, status_code=401, retryable=False
            )

        full_model = request.model or self.default_model
        api_model = full_model.removeprefix("groq/")
        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.append({"role": "user", "content": request.prompt})

        body: dict = {
            "model": api_model,
            "messages": messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "seed": request.seed,
        }
        if request.json_mode:
            body["response_format"] = {"type": "json_object"}

        # Step 2: Execute request over httpx.
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
                resp = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    json=body,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                f"Groq request timed out: {exc}", provider=self.name, status_code=504, retryable=True
            ) from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)

        # Step 3: Classify 429 / 5xx as retryable for backoff + circuit breaker fallback.
        if resp.status_code == 429 or resp.status_code >= 500:
            raise ProviderError(
                f"Groq transient HTTP {resp.status_code}",
                provider=self.name,
                status_code=resp.status_code,
                retryable=True,
            )
        if resp.status_code >= 400:
            raise ProviderError(
                f"Groq HTTP {resp.status_code}: {resp.text[:200]}",
                provider=self.name,
                status_code=resp.status_code,
                retryable=False,
            )

        data = resp.json()
        choices = data.get("choices") or []
        text = choices[0].get("message", {}).get("content", "") if choices else ""
        usage = data.get("usage") or {}
        prompt_tok = int(usage.get("prompt_tokens", 0))
        cached_tok = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
        fresh_tok = max(0, prompt_tok - cached_tok)
        out_tok = int(usage.get("completion_tokens", 0))

        return LLMResponse(
            text=text,
            provider=self.name,
            model=full_model,
            input_tokens=fresh_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            reasoning_tokens=0,
            latency_ms=latency_ms,
        )
