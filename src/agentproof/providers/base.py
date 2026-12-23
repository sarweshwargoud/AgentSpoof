# ==========================================================
# FILE: src/agentproof/providers/base.py
# PURPOSE: Unified LLM provider interface, request/response models & error taxonomy
# PART OF FLOW: Step 3 of 6 (adapter pattern decoupling business logic from vendors)
# CALLED BY: providers/*, agent/support_agent.py, evals/judges.py, guardrails/classifier.py
# CALLS: abc, dataclasses
# ==========================================================

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


class ProviderError(Exception):
    # WHAT: Normalized error raised by Gemini/Groq/Mock adapters.
    # WHY: [FREE-TIER] Distinguishes retryable errors (HTTP 429, 500, 502, 503, 504, timeout)
    #      from permanent ones (400 bad request, 401 bad API key) so we don't waste retries.
    def __init__(
        self,
        message: str,
        provider: str,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        self.retryable = retryable


@dataclass(frozen=True)
class LLMRequest:
    # WHAT: Vendor-neutral prompt request sent into ProviderGateway.
    # WHY: Same object works for Groq, Gemini, Mock, cache lookup, and cassette replay!
    # INPUT -> OUTPUT: passed to LLMProvider.generate(request).
    prompt: str
    system_prompt: str = ""
    model: str = ""
    temperature: float = 0.0
    max_tokens: int = 512
    seed: int = 42
    json_mode: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def cache_key(self, resolved_model: str) -> str:
        # WHAT: Produces a deterministic SHA-256 hash of model + prompt + params.
        # WHY: [FREE-TIER] Two identical requests ALWAYS share the same cache/cassette key.
        payload = json.dumps(
            {
                "model": resolved_model,
                "system_prompt": self.system_prompt,
                "prompt": self.prompt,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "seed": self.seed,
                "json_mode": self.json_mode,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode()).hexdigest()


@dataclass(frozen=True)
class LLMResponse:
    # WHAT: Normalized response returned by every provider adapter.
    # WHY: Gives Cost Engine exact token splits (fresh, cached, output, reasoning)
    #      and records whether cache/replay/fallback served the call!
    text: str
    provider: str
    model: str
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    latency_ms: int = 0
    cache_hit: bool = False
    replayed: bool = False
    fallback_triggered: bool = False
    requested_provider: str | None = None
    confidence: float = 0.9


class LLMProvider(ABC):
    # WHAT: Abstract base contract implemented by GeminiProvider, GroqProvider, and MockProvider.
    # WHY: Switching models or adding a new vendor takes one tiny adapter file, zero rewrites.
    name: str
    default_model: str

    @abstractmethod
    async def generate(self, request: LLMRequest) -> LLMResponse:
        # Execute one LLM call and return a normalized LLMResponse.
        raise NotImplementedError
