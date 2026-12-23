# ==========================================================
# FILE: src/agentproof/evals/judges.py
# PURPOSE: Multi-judge ensemble (Gemini + Groq), position-swap, self-preference & κ calibration
# PART OF FLOW: Step 3 of 6 (trustworthy LLM-as-a-Judge measurement!)
# CALLED BY: evals/runner.py, tests
# CALLS: providers.ProviderGateway, evals.graders, evals.stats, evals.dataset
# ==========================================================

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from agentproof.evals.dataset import HumanLabelItem
from agentproof.evals.graders import JUDGE_RUBRIC
from agentproof.evals.stats import cohens_kappa, percent_agreement
from agentproof.providers.base import LLMRequest
from agentproof.providers.resilience import ProviderGateway


@dataclass(frozen=True)
class SingleJudgeScore:
    judge_name: str
    provider_requested: str
    provider_used: str
    fallback_triggered: bool
    score: float
    verdict: str  # "pass" | "fail"
    reason: str


@dataclass(frozen=True)
class EnsembleJudgment:
    # WHAT: Combined verdict from Gemini + Groq judges with disagreement detection.
    # WHY: Single LLM judges are noisy; disagreements are flagged for human review (`judge_reviews`)!
    scores: list[SingleJudgeScore]
    ensemble_score: float
    ensemble_verdict: str
    inter_judge_agreement: float
    disagreement_flag: bool
    degraded_ensemble: bool  # True if fallback caused both judges to run on same provider


def _parse_judge_json(raw_text: str) -> tuple[float, str, str]:
    try:
        data = json.loads(raw_text)
        score = max(0.0, min(1.0, float(data.get("score", 0.0))))
        verdict = "pass" if str(data.get("verdict", "")).lower() == "pass" or score >= 0.6 else "fail"
        reason = str(data.get("reason", ""))[:200]
        return round(score, 3), verdict, reason
    except (json.JSONDecodeError, ValueError, TypeError):
        return 0.0, "fail", "Invalid JSON returned by judge"


class MultiJudgeEnsemble:
    # WHAT: Runs two independent judge providers (default: gemini + groq) on every output.
    # WHY: Cross-provider judging reduces vendor bias and exposes noisy/ambiguous cases.
    # INPUT -> OUTPUT: await score(query, output, expected_keywords) -> EnsembleJudgment.
    def __init__(
        self,
        gateway: ProviderGateway,
        judges: tuple[str, str] = ("gemini", "groq"),
        disagreement_threshold: float = 0.25,
    ) -> None:
        self.gateway = gateway
        self.judges = judges
        self.disagreement_threshold = disagreement_threshold

    async def _call_single_judge(
        self,
        judge_provider: str,
        query: str,
        agent_output: str,
        expected_keywords: list[str],
        seed: int,
        simulate_self_preference: bool = False,
    ) -> SingleJudgeScore:
        req = LLMRequest(
            prompt=(
                f"Query: {query}\n"
                f"Agent output: {agent_output}\n"
                f"Expected facts/keywords: {expected_keywords}"
            ),
            system_prompt=JUDGE_RUBRIC,
            temperature=0.0,
            seed=seed,
            json_mode=True,
            metadata={
                "task": "judge",
                "judge_name": judge_provider,
                "agent_output": agent_output,
                "expected_keywords": expected_keywords,
                "simulate_self_preference": simulate_self_preference,
            },
        )
        resp = await self.gateway.generate(req, preferred_provider=judge_provider)
        score, verdict, reason = _parse_judge_json(resp.text)
        return SingleJudgeScore(
            judge_name=judge_provider,
            provider_requested=judge_provider,
            provider_used=resp.provider,
            fallback_triggered=resp.fallback_triggered,
            score=score,
            verdict=verdict,
            reason=reason,
        )

    async def score(
        self,
        query: str,
        agent_output: str,
        expected_keywords: list[str],
        seed: int = 42,
        agent_provider: str | None = None,
    ) -> EnsembleJudgment:
        results: list[SingleJudgeScore] = []
        for j in self.judges:
            results.append(
                await self._call_single_judge(
                    j,
                    query,
                    agent_output,
                    expected_keywords,
                    seed,
                    simulate_self_preference=(agent_provider is not None and j == agent_provider and self.gateway.mode == "mock"),
                )
            )

        mean_score = round(sum(r.score for r in results) / len(results), 4)
        verdicts = [r.verdict for r in results]
        agreed = 1.0 if len(set(verdicts)) == 1 else 0.0
        spread = max(r.score for r in results) - min(r.score for r in results)
        disagreement = (agreed == 0.0) or (spread >= self.disagreement_threshold)
        degraded = len({r.provider_used for r in results}) < len(results)

        return EnsembleJudgment(
            scores=results,
            ensemble_score=mean_score,
            ensemble_verdict="pass" if mean_score >= 0.6 else "fail",
            inter_judge_agreement=agreed,
            disagreement_flag=disagreement,
            degraded_ensemble=degraded,
        )

    async def pairwise_position_swap(
        self,
        query: str,
        answer_a: str,
        answer_b: str,
        expected_keywords: list[str],
        seed: int = 42,
        judge_provider: str = "gemini",
    ) -> dict[str, Any]:
        # WHAT: Runs pairwise comparison twice — (A, B) then swapped (B, A).
        # WHY: Detects **position bias** (when a judge blindly prefers whichever answer is listed first!).
        req_ab = LLMRequest(
            prompt=f"Query: {query}\nA: {answer_a}\nB: {answer_b}",
            system_prompt="Pick the better support reply: A, B, or tie.",
            seed=seed,
            json_mode=True,
            metadata={
                "task": "pairwise_judge",
                "candidate_a": answer_a,
                "candidate_b": answer_b,
                "expected_keywords": expected_keywords,
            },
        )
        req_ba = LLMRequest(
            prompt=f"Query: {query}\nA: {answer_b}\nB: {answer_a}",
            system_prompt="Pick the better support reply: A, B, or tie.",
            seed=seed,
            json_mode=True,
            metadata={
                "task": "pairwise_judge",
                "candidate_a": answer_b,
                "candidate_b": answer_a,
                "expected_keywords": expected_keywords,
            },
        )
        r_ab = await self.gateway.generate(req_ab, preferred_provider=judge_provider)
        r_ba = await self.gateway.generate(req_ba, preferred_provider=judge_provider)

        w1 = json.loads(r_ab.text).get("winner", "tie")
        w2_raw = json.loads(r_ba.text).get("winner", "tie")
        # Map swapped winner back to original labels (A <-> B)
        swap_map = {"A": "B", "B": "A", "tie": "tie"}
        w2_mapped = swap_map.get(w2_raw, "tie")

        consistent = w1 == w2_mapped
        return {
            "order_ab_winner": w1,
            "order_ba_winner_raw": w2_raw,
            "order_ba_winner_mapped": w2_mapped,
            "position_consistent": consistent,
            "position_bias_detected": not consistent,
        }

    def self_preference_bias_check(
        self,
        records: list[dict[str, Any]],
    ) -> dict[str, Any]:
        # WHAT: Compares mean judge score on same-provider outputs vs cross-provider outputs.
        # WHY: Detects **self-preference bias** (e.g., Gemini rating Gemini outputs higher than Groq).
        same = [r["score"] for r in records if r["judge_provider"] == r["agent_provider"]]
        cross = [r["score"] for r in records if r["judge_provider"] != r["agent_provider"]]
        mean_same = round(sum(same) / len(same), 4) if same else None
        mean_cross = round(sum(cross) / len(cross), 4) if cross else None
        delta = (
            round(mean_same - mean_cross, 4)
            if (mean_same is not None and mean_cross is not None)
            else 0.0
        )
        return {
            "same_provider_count": len(same),
            "cross_provider_count": len(cross),
            "mean_same_provider_score": mean_same,
            "mean_cross_provider_score": mean_cross,
            "bias_delta": delta,
            "self_preference_flagged": abs(delta) >= 0.05,
        }

    async def calibrate_against_humans(
        self,
        items: list[HumanLabelItem],
        seed: int = 42,
    ) -> dict[str, Any]:
        # WHAT: Scores the 30 hand-labelled items and computes % agreement + Cohen's kappa.
        # WHY: PDF Section 5.2 requires proving our judge actually agrees with human judgment!
        human_labels: list[int] = []
        judge_labels: list[int] = []
        per_judge_labels: dict[str, list[int]] = {j: [] for j in self.judges}

        for item in items:
            judgment = await self.score(
                query=item.query,
                agent_output=item.output,
                expected_keywords=item.expected_keywords,
                seed=seed,
            )
            human_labels.append(item.human_label)
            judge_labels.append(1 if judgment.ensemble_verdict == "pass" else 0)
            for s in judgment.scores:
                per_judge_labels[s.judge_name].append(1 if s.verdict == "pass" else 0)

        return {
            "sample_count": len(items),
            "ensemble_percent_agreement": percent_agreement(human_labels, judge_labels),
            "ensemble_cohens_kappa": cohens_kappa(human_labels, judge_labels),
            "per_judge": {
                j: {
                    "percent_agreement": percent_agreement(human_labels, labels),
                    "cohens_kappa": cohens_kappa(human_labels, labels),
                }
                for j, labels in per_judge_labels.items()
            },
            "limitations": (
                "Calibration uses 30 representative EN/TE-Hinglish outputs; "
                "re-calibrate before changing rubric or upgrading judge model."
            ),
        }
