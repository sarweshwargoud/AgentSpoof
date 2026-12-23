# ==========================================================
# FILE: src/agentproof/evals/compare.py
# PURPOSE: Statistically significant regression gate & Markdown PR diff renderer
# PART OF FLOW: Step 3 of 6 (also powers Phase 6 GitHub Actions CI gate!)
# CALLED BY: cli.py, Phase 3 & 6 tests
# CALLS: evals.stats.paired_bootstrap_pvalue, config.load_gate_config
# ==========================================================

from __future__ import annotations

from dataclasses import dataclass

from agentproof.config import RegressionGateConfig, load_gate_config
from agentproof.evals.runner import EvalSuiteReport
from agentproof.evals.stats import paired_bootstrap_pvalue


@dataclass(frozen=True)
class GateDiffResult:
    # WHAT: Final PASS / FAIL decision comparing candidate eval run against baseline.
    # WHY: Blocks bad prompts/models in CI using statistical significance + must-pass + cost caps.
    passed_gate: bool
    exit_code: int
    pass_rate_delta: float
    p_value: float
    statistically_significant_drop: bool
    cost_delta_microusd: int
    cost_increase_ratio: float
    regressed_cases: list[str]
    improved_cases: list[str]
    must_pass_regressions: list[str]
    reasons: list[str]


def compare_runs(
    baseline: EvalSuiteReport,
    candidate: EvalSuiteReport,
    gate_config: RegressionGateConfig | None = None,
) -> GateDiffResult:
    # WHAT: Compares candidate vs baseline eval reports and returns CI gate verdict.
    # WHY: Uses paired bootstrap p-value so random noise doesn't fail PRs, while real
    #      drops (or any must-pass failure, or cost blowup) exit non-zero (1)!
    cfg = gate_config or load_gate_config().regression_gate

    # Step 1: Align common case IDs in deterministic order.
    base_map = {c.case_id: c for c in baseline.cases}
    cand_map = {c.case_id: c for c in candidate.cases}
    common_ids = sorted(set(base_map) & set(cand_map))

    base_scores = [1.0 if base_map[i].passed else 0.0 for i in common_ids]
    cand_scores = [1.0 if cand_map[i].passed else 0.0 for i in common_ids]

    regressed = [i for i in common_ids if base_map[i].passed and not cand_map[i].passed]
    improved = [i for i in common_ids if not base_map[i].passed and cand_map[i].passed]
    must_pass_reg = [
        c.case_id for c in candidate.cases if c.must_pass and not c.passed
    ]

    # Step 2: Statistical significance test for pass-rate regression.
    pass_delta = round(candidate.pass_rate - baseline.pass_rate, 4)
    p_val = paired_bootstrap_pvalue(
        base_scores,
        cand_scores,
        iterations=cfg.bootstrap_iterations,
        seed=candidate.seed,
    )
    sig_drop = (pass_delta < -cfg.max_pass_rate_drop) and (p_val < cfg.significance_alpha)

    # Step 3: Cost-per-resolved-task regression check.
    cost_delta = candidate.cost_per_resolved_task_microusd - baseline.cost_per_resolved_task_microusd
    cost_ratio = (
        cost_delta / baseline.cost_per_resolved_task_microusd
        if baseline.cost_per_resolved_task_microusd > 0
        else 0.0
    )

    # Step 4: Collect human-readable gate failure reasons.
    reasons: list[str] = []
    if sig_drop:
        reasons.append(
            f"Statistically significant pass-rate drop: {pass_delta:+.2%} (p={p_val} < {cfg.significance_alpha})."
        )
    if cfg.fail_on_must_pass_regression and must_pass_reg:
        reasons.append(f"Must-pass case(s) failed: {must_pass_reg}")
    if cost_ratio > cfg.max_cost_increase_ratio:
        reasons.append(
            f"Cost per resolved task jumped {cost_ratio:+.1%} (limit {cfg.max_cost_increase_ratio:.0%})."
        )

    passed_gate = len(reasons) == 0
    return GateDiffResult(
        passed_gate=passed_gate,
        exit_code=0 if passed_gate else 1,
        pass_rate_delta=pass_delta,
        p_value=p_val,
        statistically_significant_drop=sig_drop,
        cost_delta_microusd=cost_delta,
        cost_increase_ratio=round(cost_ratio, 4),
        regressed_cases=regressed,
        improved_cases=improved,
        must_pass_regressions=must_pass_reg,
        reasons=reasons,
    )


def render_markdown_diff(
    baseline: EvalSuiteReport,
    candidate: EvalSuiteReport,
    diff: GateDiffResult,
) -> str:
    # WHAT: Renders a crisp Markdown report posted as a GitHub PR comment.
    # WHY: Engineers see exact regressions, CI bounds, cost delta, and exit verdict at a glance!
    badge = "PASS" if diff.passed_gate else "FAIL"
    lines = [
        f"## AgentProof Regression Gate — **{badge}**",
        "",
        "| Metric | Baseline | Candidate | Delta |",
        "|---|---|---|---|",
        f"| Prompt Version | `{baseline.prompt_version}` (`{baseline.prompt_hash}`) | `{candidate.prompt_version}` (`{candidate.prompt_hash}`) | — |",
        f"| Pass Rate (95% CI) | {baseline.pass_rate:.2%} {baseline.pass_rate_ci_95} | {candidate.pass_rate:.2%} {candidate.pass_rate_ci_95} | {diff.pass_rate_delta:+.2%} (p={diff.p_value}) |",
        f"| Cost / Resolved Task (micro-USD) | {baseline.cost_per_resolved_task_microusd} | {candidate.cost_per_resolved_task_microusd} | {diff.cost_delta_microusd:+d} ({diff.cost_increase_ratio:+.1%}) |",
        f"| Latency p50 / p95 / p99 (ms) | {baseline.latency_ms['p50']} / {baseline.latency_ms['p95']} / {baseline.latency_ms['p99']} | {candidate.latency_ms['p50']} / {candidate.latency_ms['p95']} / {candidate.latency_ms['p99']} | — |",
        f"| Must-pass Failures | {len(baseline.must_pass_failures)} | {len(candidate.must_pass_failures)} | — |",
        "",
    ]
    if diff.reasons:
        lines.append("### Gate Failure Reasons")
        for r in diff.reasons:
            lines.append(f"- {r}")
        lines.append("")
    if diff.regressed_cases:
        preview = ", ".join(f"`{c}`" for c in diff.regressed_cases[:15])
        lines.append(f"**Regressed cases ({len(diff.regressed_cases)}):** {preview}")
    if diff.improved_cases:
        preview = ", ".join(f"`{c}`" for c in diff.improved_cases[:15])
        lines.append(f"**Improved cases ({len(diff.improved_cases)}):** {preview}")
    if not diff.regressed_cases and not diff.improved_cases:
        lines.append("No individual case flips between baseline and candidate.")
    return "\n".join(lines) + "\n"
