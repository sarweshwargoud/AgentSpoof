# ==========================================================
# FILE: src/agentproof/cost/pricing.py
# PURPOSE: Exact integer micro-dollar token cost calculator (zero float math!)
# PART OF FLOW: Step 2 of 6 (cost attribution for traces, evals & router)
# CALLED BY: services/traces.py, evals/runner.py, cost/router.py, tests
# CALLS: agentproof.config.PricingConfig
# ==========================================================

from __future__ import annotations

from dataclasses import dataclass

from agentproof.config import PricingConfig, load_pricing_config

ONE_MILLION = 1_000_000


class UnknownModelError(ValueError):
    # Raised when a caller requests cost math for a model missing from config/pricing.yaml.
    pass


@dataclass(frozen=True)
class CostBreakdown:
    # WHAT: Exact integer micro-dollar breakdown for a single LLM call/span.
    # WHY: [MONEY] Splitting input, cached input, output, and reasoning costs makes audits trivial.
    # INPUT -> OUTPUT: returned by PricingCalculator.compute_cost().
    model: str
    input_cost_microusd: int
    cached_input_cost_microusd: int
    output_cost_microusd: int
    total_microusd: int
    is_shadow: bool


def _scale_per_million(tokens: int, rate_per_1m: int, rounding_mode: str) -> int:
    # WHAT: Computes `tokens * rate_per_1m / 1_000_000` using pure integer arithmetic.
    # WHY: [MONEY] Integer division avoids floating-point representation bugs completely.
    # INPUT -> OUTPUT: (1000, 300_000, "ceil") -> 300 (exact int).
    if tokens < 0 or rate_per_1m < 0:
        raise ValueError("Tokens and rates must be non-negative integers.")
    numerator = tokens * rate_per_1m
    if numerator == 0:
        return 0
    if rounding_mode == "ceil":
        # Classic integer ceiling trick: (a + b - 1) // b
        return (numerator + ONE_MILLION - 1) // ONE_MILLION
    if rounding_mode == "floor":
        return numerator // ONE_MILLION
    # half_up rounding in pure integer math
    return (numerator + (ONE_MILLION // 2)) // ONE_MILLION


class PricingCalculator:
    # WHAT: Loads config/pricing.yaml and computes exact micro-dollar totals per call.
    # WHY: [MONEY] Pinned rate cards make historical cost comparisons reproducible.
    # INPUT -> OUTPUT: compute_cost(model, in_tok, cached_tok, out_tok, reason_tok) -> CostBreakdown.
    def __init__(self, config: PricingConfig | None = None) -> None:
        self.config = config or load_pricing_config()

    def compute_cost(
        self,
        model: str,
        input_tokens: int = 0,
        cached_input_tokens: int = 0,
        output_tokens: int = 0,
        reasoning_tokens: int = 0,
    ) -> CostBreakdown:
        # Step 1: Reject negative token counts immediately.
        for name, val in (
            ("input_tokens", input_tokens),
            ("cached_input_tokens", cached_input_tokens),
            ("output_tokens", output_tokens),
            ("reasoning_tokens", reasoning_tokens),
        ):
            if val < 0:
                raise ValueError(f"{name} cannot be negative (got {val}).")

        # Step 2: Look up pinned model rate card.
        rate = self.config.models.get(model)
        if rate is None:
            raise UnknownModelError(
                f"Model '{model}' is not pinned in config/pricing.yaml."
            )

        # Step 3: Split fresh input vs cached input tokens.
        # [EDGE] If caller passes cached_input_tokens as a subset of total input_tokens,
        # we clamp fresh input at 0 only if cached > input; here `input_tokens` is fresh
        # non-cached input tokens (explicitly documented in schema).
        mode = self.config.rounding_mode
        input_cost = _scale_per_million(input_tokens, rate.input_microusd_per_1m, mode)
        cached_cost = _scale_per_million(
            cached_input_tokens, rate.cached_input_microusd_per_1m, mode
        )

        # Step 4: Reasoning tokens (hidden thinking tokens) are billed at output rate.
        # Example: 100 visible output + 400 reasoning = 500 billable output tokens.
        billable_output = (
            output_tokens + reasoning_tokens
            if self.config.reasoning_billed_as_output
            else output_tokens
        )
        output_cost = _scale_per_million(
            billable_output, rate.output_microusd_per_1m, mode
        )

        total = input_cost + cached_cost + output_cost
        return CostBreakdown(
            model=model,
            input_cost_microusd=input_cost,
            cached_input_cost_microusd=cached_cost,
            output_cost_microusd=output_cost,
            total_microusd=total,
            is_shadow=rate.is_free_tier_shadow,
        )
