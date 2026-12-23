# ==========================================================
# FILE: src/agentproof/providers/gemini.py
# PURPOSE: Google AI Studio free-tier adapter (gemini-2.5-flash / flash-lite)
# PART OF FLOW: Step 3 of 6 (live Gemini provider over REST via httpx)
# CALLED BY: ProviderGateway
# CALLS: httpx
# ==========================================================

from __future__ import annotations

import time

import httpx

from agentproof.providers.base import LLMProvider, LLMRequest, LLMResponse, ProviderError


class GeminiProvider(LLMProvider):
    # WHAT: Calls Google AI Studio's Generative Language REST API cleanly.
    # WHY: Using httpx directly keeps dependencies light, handles 429/5xx cleanly,
    #      and makes contract testing trivial with httpx.MockTransport!
    # INPUT -> OUTPUT: LLMRequest -> LLMResponse (or retryable ProviderError).
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        default_model: str = "gemini/gemini-3.5-flash-lite",
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self.default_model = default_model
        self._timeout = timeout_seconds
        self._transport = transport

    async def generate(self, request: LLMRequest) -> LLMResponse:
        # Step 1: Fail fast (non-retryable) if API key is missing.
        if not self._api_key:
            raise ProviderError(
                "GEMINI_API_KEY is not set.", provider=self.name, status_code=401, retryable=False
            )

        # Step 2: Strip optional "gemini/" prefix for the Google REST path.
        full_model = request.model or self.default_model
        api_model = full_model.removeprefix("gemini/")
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{api_model}:generateContent"
        )
        body: dict = {
            "contents": [{"role": "user", "parts": [{"text": request.prompt}]}],
            "generationConfig": {
                "temperature": request.temperature,
                "maxOutputTokens": request.max_tokens,
            },
        }
        if request.system_prompt:
            body["systemInstruction"] = {"parts": [{"text": request.system_prompt}]}
        if request.json_mode:
            body["generationConfig"]["responseMimeType"] = "application/json"

        # Step 3: Send request with key in header (never in URL logs!).
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
                resp = await client.post(
                    url,
                    json=body,
                    headers={"x-goog-api-key": self._api_key},
                )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                f"Gemini request timed out: {exc}", provider=self.name, status_code=504, retryable=True
            ) from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)

        # Step 4: Map HTTP 429 / 5xx -> retryable ProviderError.
        if resp.status_code == 429 or resp.status_code >= 500:
            raise ProviderError(
                f"Gemini transient HTTP {resp.status_code}",
                provider=self.name,
                status_code=resp.status_code,
                retryable=True,
            )
        if resp.status_code >= 400:
            raise ProviderError(
                f"Gemini HTTP {resp.status_code}: {resp.text[:200]}",
                provider=self.name,
                status_code=resp.status_code,
                retryable=False,
            )

        data = resp.json()
        candidates = data.get("candidates") or []
        text = ""
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            text = "".join(p.get("text", "") for p in parts)

        usage = data.get("usageMetadata") or {}
        prompt_tok = int(usage.get("promptTokenCount", 0))
        cached_tok = int(usage.get("cachedContentTokenCount", 0))
        fresh_tok = max(0, prompt_tok - cached_tok)
        out_tok = int(usage.get("candidatesTokenCount", 0))
        reasoning_tok = int(usage.get("thoughtsTokenCount", 0))

        return LLMResponse(
            text=text,
            provider=self.name,
            model=full_model,
            input_tokens=fresh_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            reasoning_tokens=reasoning_tok,
            latency_ms=latency_ms,
        )
