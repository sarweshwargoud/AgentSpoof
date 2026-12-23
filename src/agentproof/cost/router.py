# ==========================================================
# FILE: src/agentproof/cost/router.py
# PURPOSE: Cheap-first model router experiment + cost vs pass-rate comparison chart
# PART OF FLOW: Step 3 of 6 (cost optimization proof!)
# CALLED BY: CLI, reports, Phase 3 tests
# CALLS: agent.SupportAgent, cost.pricing.PricingCalculator, evals.graders
# ==========================================================

from __future__ import annotations

from dataclasses import dataclass

from agentproof.agent.support_agent import SupportAgent
from agentproof.cost.pricing import PricingCalculator
from agentproof.evals.dataset import GoldenDataset
from agentproof.evals.graders import grade_deterministic


@dataclass(frozen=True)
class RouterStrategyResult:
    strategy: str
    pass_rate: float
    total_cost_microusd: int
    cost_per_resolved_microusd: int
    escalated_count: int
    total_cases: int


async def run_model_router_experiment(
    agent: SupportAgent,
    dataset: GoldenDataset,
    cheap_model: str = "mock/agentproof-mock-v1",
    strong_model: str = "mock/agentproof-mock-strong-v1",
    escalation_threshold: float = 0.80,
    seed: int = 42,
    calculator: PricingCalculator | None = None,
) -> dict:
    # WHAT: Compares 3 strategies on the same golden set:
    #       1) cheap_only   (lowest cost)
    #       2) router       (cheap first, escalate to strong if confidence < threshold)
    #       3) strong_only  (highest cost baseline)
    # WHY: Proves "I cut cost per task by N% with no pass-rate loss" (PDF Section 10)!
    calc = calculator or PricingCalculator()

    def _cost(spans: list[dict], model_id: str) -> int:
        c = 0
        for s in spans:
            if s.get("span_type") == "llm":
                c += calc.compute_cost(
                    model=model_id,
                    input_tokens=int(s.get("input_tokens", 0)),
                    cached_input_tokens=int(s.get("cached_input_tokens", 0)),
                    output_tokens=int(s.get("output_tokens", 0)),
                    reasoning_tokens=int(s.get("reasoning_tokens", 0)),
                ).total_microusd
        return c

    cheap_pass = cheap_cost = 0
    strong_pass = strong_cost = 0
    router_pass = router_cost = escalated = 0

    for case in dataset.cases:
        # Run cheap model
        r_cheap = await agent.run(case.query, seed=seed, model_override=cheap_model)
        d_cheap = grade_deterministic(
            r_cheap.output_text, r_cheap.tools_called, case.expected_tool, case.expected_args, case.expected_keywords
        )
        c_cheap = _cost(r_cheap.spans, cheap_model)
        cheap_pass += 1 if d_cheap.passed else 0
        cheap_cost += c_cheap

        # Run strong model
        r_strong = await agent.run(case.query, seed=seed, model_override=strong_model)
        d_strong = grade_deterministic(
            r_strong.output_text, r_strong.tools_called, case.expected_tool, case.expected_args, case.expected_keywords
        )
        c_strong = _cost(r_strong.spans, strong_model)
        strong_pass += 1 if d_strong.passed else 0
        strong_cost += c_strong

        # Router: start cheap; escalate ONLY when confidence < threshold
        if r_cheap.confidence < escalation_threshold:
            escalated += 1
            router_pass += 1 if d_strong.passed else 0
            router_cost += c_cheap + c_strong
        else:
            router_pass += 1 if d_cheap.passed else 0
            router_cost += c_cheap

    n = max(1, len(dataset.cases))
    strategies = [
        RouterStrategyResult("cheap_only", round(cheap_pass / n, 4), cheap_cost, cheap_cost // max(1, cheap_pass), 0, n),
        RouterStrategyResult("router", round(router_pass / n, 4), router_cost, router_cost // max(1, router_pass), escalated, n),
        RouterStrategyResult("strong_only", round(strong_pass / n, 4), strong_cost, strong_cost // max(1, strong_pass), n, n),
    ]
    savings_pct = (
        round(((strong_cost - router_cost) / strong_cost) * 100.0, 2) if strong_cost > 0 else 0.0
    )

    return {
        "escalation_threshold": escalation_threshold,
        "savings_vs_strong_pct": savings_pct,
        "strategies": [s.__dict__ for s in strategies],
        "ascii_chart": render_router_ascii_chart(strategies),
    }


def render_router_ascii_chart(strategies: list[RouterStrategyResult]) -> str:
    # WHAT: Renders a tiny cost vs pass-rate bar chart for logs/Markdown reports.
    max_cost = max((s.total_cost_microusd for s in strategies), default=1) or 1
    lines = ["Cost vs Pass-Rate (micro-USD)"]
    for s in strategies:
        bar_len = int((s.total_cost_microusd / max_cost) * 24)
        bar = "#" * max(1, bar_len)
        lines.append(
            f"  {s.strategy:<12} | {bar:<24} | {s.total_cost_microusd:>7} uUSD | pass={s.pass_rate:.1%} | esc={s.escalated_count}/{s.total_cases}"
        )
    return "\n".join(lines)
