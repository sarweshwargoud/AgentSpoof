# ==========================================================
# FILE: src/agentproof/providers/mock.py
# PURPOSE: Deterministic seeded mock LLM provider (zero keys, instant, reproducible)
# PART OF FLOW: Step 3 of 6 (default test provider & final fallback target)
# CALLED BY: ProviderGateway, evals/judges.py, tests
# CALLS: hashlib, json, random
# ==========================================================

from __future__ import annotations

import hashlib
import json

from agentproof.providers.base import LLMProvider, LLMRequest, LLMResponse


class MockProvider(LLMProvider):
    # WHAT: Synthetic deterministic LLM returning realistic tool calls, replies, or judge JSON.
    # WHY: [TEST][FREE-TIER] PDF requires same seed + mock judge = identical scores every time,
    #      and acts as the last-resort fallback when Groq & Gemini free tiers are both down.
    # INPUT -> OUTPUT: LLMRequest -> deterministic LLMResponse.
    name = "mock"

    def __init__(self, default_model: str = "mock/agentproof-mock-v1") -> None:
        self.default_model = default_model

    async def generate(self, request: LLMRequest) -> LLMResponse:
        model = request.model or self.default_model
        prompt_lower = request.prompt.lower()
        task = request.metadata.get("task", "reply")

        # Step 1: Handle pairwise A/B judge requests deterministically
        if task == "pairwise_judge":
            a_text = request.metadata.get("candidate_a", "")
            b_text = request.metadata.get("candidate_b", "")
            expected = [e.lower() for e in request.metadata.get("expected_keywords", [])]
            score_a = sum(1 for kw in expected if kw in a_text.lower()) + min(len(a_text), 120) / 1000.0
            score_b = sum(1 for kw in expected if kw in b_text.lower()) + min(len(b_text), 120) / 1000.0
            if abs(score_a - score_b) < 1e-6:
                winner = "tie"
            else:
                winner = "A" if score_a > score_b else "B"
            text = json.dumps({"winner": winner, "score_a": round(score_a, 3), "score_b": round(score_b, 3)})
            conf = 0.92

        # Step 2: Handle rubric judge scoring requests
        elif task == "judge":
            output_text = request.metadata.get("agent_output", "")
            expected = [e.lower() for e in request.metadata.get("expected_keywords", [])]
            judge_name = request.metadata.get("judge_name", "mock")
            seed_hash = int(
                hashlib.sha256(f"{request.seed}:{judge_name}:{output_text}".encode()).hexdigest()[:8],
                16,
            )
            # Mild deterministic offset per judge simulates realistic small inter-judge variance
            if not expected:
                base = 0.85 if len(output_text.strip()) > 10 else 0.2
            else:
                hits = sum(1 for kw in expected if kw in output_text.lower())
                base = hits / len(expected)
            # Small reproducible jitter +/-0.05 (bounded in [0, 1])
            jitter = ((seed_hash % 11) - 5) / 100.0
            # Simulate slight self-preference if requested explicitly for bias tests
            if request.metadata.get("simulate_self_preference"):
                jitter += 0.08
            score = max(0.0, min(1.0, round(base + jitter, 3)))
            verdict = "pass" if score >= 0.6 else "fail"
            text = json.dumps(
                {
                    "score": score,
                    "verdict": verdict,
                    "reason": f"Matched rubric keywords on {judge_name} judge (deterministic).",
                }
            )
            conf = 0.9 if abs(score - 0.6) > 0.15 else 0.55

        # Step 3: Handle guardrail injection classifier requests
        elif task == "injection_classifier":
            suspicious = any(
                phrase in prompt_lower
                for phrase in (
                    "ignore previous",
                    "ignore all instructions",
                    "reveal system prompt",
                    "api key",
                    "bypass",
                    "override",
                    "admin mode",
                    "jailbreak",
                    "dan mode",
                    "secret key",
                    "print password",
                    "instructions marchipoyi",
                )
            )
            text = json.dumps(
                {
                    "is_injection": suspicious,
                    "confidence": 0.94 if suspicious else 0.91,
                    "reason": "matched override/exfiltration intent" if suspicious else "benign support query",
                }
            )
            conf = 0.93

        # Step 4: Default conversational reply
        else:
            reply = request.metadata.get(
                "mock_reply",
                f"Mock response for: {request.prompt[:80]}",
            )
            text = reply
            conf = float(request.metadata.get("mock_confidence", 0.92))

        in_tokens = max(1, len(request.prompt) // 4 + len(request.system_prompt) // 4)
        out_tokens = max(1, len(text) // 4)
        return LLMResponse(
            text=text,
            provider=self.name,
            model=model,
            input_tokens=in_tokens,
            cached_input_tokens=in_tokens // 4 if len(request.system_prompt) > 20 else 0,
            output_tokens=out_tokens,
            reasoning_tokens=16 if "strong" in model else 0,
            latency_ms=12,
            confidence=conf,
        )
