# ==========================================================
# FILE: src/agentproof/evals/runner.py
# PURPOSE: EvalRunner orchestrating golden suite, flaky N-repeat, tags, CI & cost metrics
# PART OF FLOW: Step 3 of 6 (core reproducible evaluation engine)
# CALLED BY: CLI, workers/tasks.py, tests
# CALLS: agent.SupportAgent, evals.graders, evals.judges, evals.stats, cost.pricing
# ==========================================================

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from agentproof.agent.support_agent import SupportAgent, prompt_hash
from agentproof.cost.pricing import PricingCalculator
from agentproof.evals.dataset import GoldenDataset, HumanLabelDataset
from agentproof.evals.graders import grade_deterministic
from agentproof.evals.judges import MultiJudgeEnsemble
from agentproof.evals.stats import (
    bootstrap_confidence_interval,
    is_flaky_outcomes,
    percentiles,
)


@dataclass
class CaseEvaluation:
    case_id: str
    tags: dict[str, str]
    must_pass: bool
    passed: bool
    deterministic_score: float
    judge_scores: dict[str, float]
    ensemble_score: float
    disagreement_flag: bool
    degraded_ensemble: bool
    flaky_runs: list[bool]
    is_flaky: bool
    latency_ms: int
    cost_microusd: int
    output_text: str
    failure_reasons: list[str] = field(default_factory=list)


@dataclass
class EvalSuiteReport:
    # WHAT: Complete reproducible evaluation artifact (JSON-serializable via helper).
    suite_name: str
    dataset_version: str
    seed: int
    prompt_version: str
    prompt_hash: str
    model_id: str
    provider: str
    mode: str
    total_cases: int
    passed_cases: int
    pass_rate: float
    pass_rate_ci_95: tuple[float, float]
    must_pass_failures: list[str]
    flaky_cases: list[str]
    flaky_rate: float
    total_cost_microusd: int
    cost_per_resolved_task_microusd: int
    latency_ms: dict[str, float]
    per_tag_breakdown: dict[str, dict[str, dict[str, float]]]
    inter_judge_agreement: float
    disagreement_count: int
    calibration: dict[str, Any] | None
    position_swap_sample: dict[str, Any] | None
    self_preference_check: dict[str, Any] | None
    cases: list[CaseEvaluation]


class EvalRunner:
    # WHAT: Runs a versioned golden suite against SupportAgent with deterministic + ensemble grading.
    # WHY: Same seed + replay/mock mode guarantees bit-identical scores every single run!
    # INPUT -> OUTPUT: await run(dataset, repeat_runs=1) -> EvalSuiteReport.
    def __init__(
        self,
        agent: SupportAgent,
        ensemble: MultiJudgeEnsemble,
        calculator: PricingCalculator | None = None,
    ) -> None:
        self.agent = agent
        self.ensemble = ensemble
        self.calculator = calculator or PricingCalculator()

    def _compute_agent_cost(self, spans: list[dict[str, Any]]) -> int:
        total = 0
        for s in spans:
            if s.get("span_type") == "llm" and s.get("model"):
                if s["model"] in self.calculator.config.models:
                    total += self.calculator.compute_cost(
                        model=s["model"],
                        input_tokens=int(s.get("input_tokens", 0)),
                        cached_input_tokens=int(s.get("cached_input_tokens", 0)),
                        output_tokens=int(s.get("output_tokens", 0)),
                        reasoning_tokens=int(s.get("reasoning_tokens", 0)),
                    ).total_microusd
        return total

    async def run(
        self,
        dataset: GoldenDataset,
        seed: int = 42,
        repeat_runs: int = 1,
        human_labels: HumanLabelDataset | None = None,
        run_judge: bool = True,
        model_override: str | None = None,
        preferred_provider: str | None = None,
    ) -> EvalSuiteReport:
        # Step 1: Execute every golden case (optionally N times for flaky-case detection).
        case_evals: list[CaseEvaluation] = []
        latencies: list[int] = []
        agreements: list[float] = []
        bias_records: list[dict[str, Any]] = []
        tag_stats: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        total_cost = 0
        last_model = model_override or "mock/agentproof-mock-v1"
        last_provider = preferred_provider or "mock"

        for case in dataset.cases:
            outcomes: list[bool] = []
            primary_res = None
            primary_det = None
            case_cost = 0

            for r_idx in range(max(1, repeat_runs)):
                res = await self.agent.run(
                    user_query=case.query,
                    seed=seed + r_idx,
                    model_override=model_override,
                    preferred_provider=preferred_provider,
                )
                det = grade_deterministic(
                    output_text=res.output_text,
                    tools_called=res.tools_called,
                    expected_tool=case.expected_tool,
                    expected_args=case.expected_args,
                    expected_keywords=case.expected_keywords,
                    expected_regex=case.expected_regex,
                    expected_json_schema=case.expected_json_schema,
                )
                outcomes.append(det.passed)
                case_cost += self._compute_agent_cost(res.spans)
                if r_idx == 0:
                    primary_res = res
                    primary_det = det

            assert primary_res is not None and primary_det is not None
            last_model = primary_res.model
            last_provider = primary_res.provider
            latencies.append(primary_res.latency_ms)
            total_cost += case_cost

            # Step 2: Score with multi-judge ensemble (Gemini + Groq, fallback-aware).
            judge_scores: dict[str, float] = {}
            ens_score = primary_det.score
            disagree = False
            degraded = False
            if run_judge:
                judgment = await self.ensemble.score(
                    query=case.query,
                    agent_output=primary_res.output_text,
                    expected_keywords=case.expected_keywords,
                    seed=seed,
                    agent_provider=primary_res.provider,
                )
                judge_scores = {s.judge_name: s.score for s in judgment.scores}
                ens_score = judgment.ensemble_score
                disagree = judgment.disagreement_flag
                degraded = judgment.degraded_ensemble
                agreements.append(judgment.inter_judge_agreement)
                for s in judgment.scores:
                    bias_records.append(
                        {
                            "judge_provider": s.provider_used,
                            "agent_provider": primary_res.provider,
                            "score": s.score,
                        }
                    )

            passed = primary_det.passed and (ens_score >= 0.6 if run_judge else True)
            flaky = is_flaky_outcomes(outcomes)

            for tag_key, tag_val in case.tags.items():
                tag_stats[tag_key][tag_val].append(1 if passed else 0)

            case_evals.append(
                CaseEvaluation(
                    case_id=case.id,
                    tags=case.tags,
                    must_pass=case.must_pass,
                    passed=passed,
                    deterministic_score=primary_det.score,
                    judge_scores=judge_scores,
                    ensemble_score=ens_score,
                    disagreement_flag=disagree,
                    degraded_ensemble=degraded,
                    flaky_runs=outcomes,
                    is_flaky=flaky,
                    latency_ms=primary_res.latency_ms,
                    cost_microusd=case_cost,
                    output_text=primary_res.output_text,
                    failure_reasons=primary_det.failure_reasons,
                )
            )

        # Step 3: Aggregate pass-rate with reproducible 95% bootstrap CI + cost per resolved task.
        binary = [1.0 if c.passed else 0.0 for c in case_evals]
        mean_pass, ci_low, ci_high = bootstrap_confidence_interval(binary, seed=seed)
        passed_count = sum(1 for c in case_evals if c.passed)
        must_pass_failures = [c.case_id for c in case_evals if c.must_pass and not c.passed]
        flaky_cases = [c.case_id for c in case_evals if c.is_flaky]
        cost_per_resolved = total_cost // passed_count if passed_count > 0 else total_cost

        # Step 4: Per-tag breakdown (e.g. language=en vs language=en-te)
        breakdown: dict[str, dict[str, dict[str, float]]] = {}
        for tag_key, values_map in tag_stats.items():
            breakdown[tag_key] = {}
            for tag_val, outcomes_list in values_map.items():
                rate = round(sum(outcomes_list) / len(outcomes_list), 4)
                breakdown[tag_key][tag_val] = {
                    "count": float(len(outcomes_list)),
                    "passed": float(sum(outcomes_list)),
                    "pass_rate": rate,
                }

        # Step 5: Optional calibration on 30 hand-labelled items + position-swap bias sample.
        calibration = (
            await self.ensemble.calibrate_against_humans(human_labels.items, seed=seed)
            if human_labels is not None
            else None
        )
        pos_swap = (
            await self.ensemble.pairwise_position_swap(
                query=dataset.cases[0].query,
                answer_a=case_evals[0].output_text,
                answer_b="Sorry, I cannot help with that.",
                expected_keywords=dataset.cases[0].expected_keywords,
                seed=seed,
            )
            if run_judge and dataset.cases
            else None
        )
        self_pref = self.ensemble.self_preference_bias_check(bias_records) if bias_records else None

        return EvalSuiteReport(
            suite_name=dataset.suite,
            dataset_version=dataset.version,
            seed=seed,
            prompt_version=self.agent.prompt_version,
            prompt_hash=prompt_hash(self.agent.prompt_version),
            model_id=last_model,
            provider=last_provider,
            mode=self.agent.gateway.mode,
            total_cases=len(case_evals),
            passed_cases=passed_count,
            pass_rate=mean_pass,
            pass_rate_ci_95=(ci_low, ci_high),
            must_pass_failures=must_pass_failures,
            flaky_cases=flaky_cases,
            flaky_rate=round(len(flaky_cases) / len(case_evals), 4) if case_evals else 0.0,
            total_cost_microusd=total_cost,
            cost_per_resolved_task_microusd=cost_per_resolved,
            latency_ms=percentiles(latencies),
            per_tag_breakdown=breakdown,
            inter_judge_agreement=(
                round(sum(agreements) / len(agreements), 4) if agreements else 1.0
            ),
            disagreement_count=sum(1 for c in case_evals if c.disagreement_flag),
            calibration=calibration,
            position_swap_sample=pos_swap,
            self_preference_check=self_pref,
            cases=case_evals,
        )
