# ==========================================================
# FILE: tests/integration/test_phase3_eval_engine.py
# PURPOSE: Phase 3 tests for RAG agent, 84+ golden set, multi-judge, κ, CI gate & router
# PART OF FLOW: Step 3 of 6 (Phase 3 gate verification)
# CALLED BY: pytest
# CALLS: agentproof.agent.*, agentproof.evals.*, agentproof.cost.router
# ==========================================================

from __future__ import annotations

import pytest

from agentproof.agent.support_agent import SupportAgent
from agentproof.agent.tools import DEFAULT_FAQ_PATH, execute_tool
from agentproof.agent.vector_store import LocalVectorStore
from agentproof.cost.router import run_model_router_experiment
from agentproof.evals.compare import compare_runs, render_markdown_diff
from agentproof.evals.dataset import load_golden_dataset, load_human_labels
from agentproof.evals.graders import grade_deterministic
from agentproof.evals.judges import MultiJudgeEnsemble
from agentproof.evals.runner import EvalRunner
from agentproof.evals.stats import (
    bootstrap_confidence_interval,
    cohens_kappa,
    is_flaky_outcomes,
    paired_bootstrap_pvalue,
    percentiles,
)
from agentproof.providers.cache import ResponseCache
from agentproof.providers.mock import MockProvider
from agentproof.providers.resilience import ProviderGateway


def _make_mock_gateway() -> ProviderGateway:
    mock = MockProvider()
    return ProviderGateway(
        providers={"gemini": mock, "groq": mock, "mock": mock},
        cache=ResponseCache(backend="memory"),
        mode="mock",
    )


@pytest.mark.integration
def test_datasets_meet_upgraded_counts_and_multilingual_tags() -> None:
    golden = load_golden_dataset()
    labels = load_human_labels()
    assert len(golden.cases) >= 80
    assert len(labels.items) == 30
    languages = {c.tags.get("language") for c in golden.cases}
    assert "en" in languages
    assert "en-te" in languages
    assert "en-hi" in languages


@pytest.mark.integration
def test_local_vector_store_and_tools() -> None:
    store = LocalVectorStore()
    count = store.load_yaml(DEFAULT_FAQ_PATH)
    assert count >= 12
    hits = store.search("cash on delivery handling fee COD", top_k=2)
    assert hits and hits[0].doc_id == "faq-cod-01"

    r_ord = execute_tool("order_lookup", {"order_id": "ORD-101"}, vector_store=store)
    assert "shipped" in r_ord.output
    r_ref_no = execute_tool("issue_refund", {"order_id": "ORD-104"}, vector_store=store)
    assert "non-refundable" in r_ref_no.output
    r_bad = execute_tool("not_a_tool", {}, vector_store=store)
    assert r_bad.status == "error"


@pytest.mark.integration
def test_deterministic_graders_cover_all_types() -> None:
    ok = grade_deterministic(
        output_text='{"status": "shipped", "eta": 2}',
        tools_called=[{"name": "order_lookup", "args": {"order_id": "ORD-101"}}],
        expected_tool="order_lookup",
        expected_args={"order_id": "ORD-101"},
        expected_keywords=["shipped"],
        expected_regex=r'"eta":\s*\d+',
        expected_json_schema={
            "type": "object",
            "required": ["status", "eta"],
            "properties": {"status": {"type": "string"}, "eta": {"type": "integer"}},
        },
    )
    assert ok.passed is True
    assert ok.score == 1.0

    bad = grade_deterministic(
        output_text="not json",
        tools_called=[],
        expected_tool="order_lookup",
        expected_args={"order_id": "ORD-101"},
        expected_json_schema={"type": "object"},
    )
    assert bad.passed is False
    assert len(bad.failure_reasons) == 2


@pytest.mark.integration
async def test_reproducible_evals_same_seed_and_calibration_kappa() -> None:
    gw = _make_mock_gateway()
    store = LocalVectorStore()
    store.load_yaml(DEFAULT_FAQ_PATH)
    agent = SupportAgent(gw, vector_store=store, prompt_version="v1_good")
    ensemble = MultiJudgeEnsemble(gw)
    runner = EvalRunner(agent, ensemble)

    golden = load_golden_dataset()
    labels = load_human_labels()

    # Two runs with SAME seed must yield bit-identical scores & cost!
    rep1 = await runner.run(golden, seed=42, repeat_runs=2, human_labels=labels)
    rep2 = await runner.run(golden, seed=42, repeat_runs=2, human_labels=labels)

    assert rep1.pass_rate == rep2.pass_rate
    assert rep1.pass_rate_ci_95 == rep2.pass_rate_ci_95
    assert rep1.total_cost_microusd == rep2.total_cost_microusd
    assert [c.ensemble_score for c in rep1.cases] == [c.ensemble_score for c in rep2.cases]
    assert rep1.pass_rate >= 0.85

    # Calibration on 30 hand-labelled items -> strong Cohen's kappa reported!
    assert rep1.calibration is not None
    assert rep1.calibration["sample_count"] == 30
    assert rep1.calibration["ensemble_cohens_kappa"] >= 0.7
    assert rep1.calibration["ensemble_percent_agreement"] >= 0.85

    # Position-swap bias check + self-preference bias check included
    assert rep1.position_swap_sample is not None
    assert rep1.position_swap_sample["position_consistent"] is True
    assert rep1.self_preference_check is not None
    assert "en-te" in rep1.per_tag_breakdown["language"]
    assert rep1.latency_ms["p95"] >= rep1.latency_ms["p50"]


@pytest.mark.integration
async def test_statistical_regression_gate_blocks_bad_prompt_and_passes_clean() -> None:
    gw = _make_mock_gateway()
    store = LocalVectorStore()
    store.load_yaml(DEFAULT_FAQ_PATH)
    ensemble = MultiJudgeEnsemble(gw)
    golden = load_golden_dataset()

    good_agent = SupportAgent(gw, vector_store=store, prompt_version="v1_good")
    bad_agent = SupportAgent(gw, vector_store=store, prompt_version="v2_bad")

    base_rep = await EvalRunner(good_agent, ensemble).run(golden, seed=42)
    clean_rep = await EvalRunner(good_agent, ensemble).run(golden, seed=42)
    bad_rep = await EvalRunner(bad_agent, ensemble).run(golden, seed=42)

    # Clean change passes with exit code 0
    clean_diff = compare_runs(base_rep, clean_rep)
    assert clean_diff.passed_gate is True
    assert clean_diff.exit_code == 0

    # Deliberately bad prompt fails statistically with exit code 1 + Markdown diff!
    bad_diff = compare_runs(base_rep, bad_rep)
    assert bad_diff.passed_gate is False
    assert bad_diff.exit_code == 1
    assert bad_diff.statistically_significant_drop is True
    assert bad_diff.p_value < 0.05
    assert len(bad_diff.regressed_cases) > 20
    md = render_markdown_diff(base_rep, bad_rep, bad_diff)
    assert "FAIL" in md
    assert "Regressed cases" in md


@pytest.mark.integration
async def test_model_router_experiment_saves_cost() -> None:
    gw = _make_mock_gateway()
    store = LocalVectorStore()
    store.load_yaml(DEFAULT_FAQ_PATH)
    agent = SupportAgent(gw, vector_store=store, prompt_version="v1_good")
    golden = load_golden_dataset()

    result = await run_model_router_experiment(agent, golden, escalation_threshold=0.80, seed=42)
    assert result["savings_vs_strong_pct"] > 30.0
    assert "Cost vs Pass-Rate" in result["ascii_chart"]
    strats = {s["strategy"]: s for s in result["strategies"]}
    assert strats["router"]["total_cost_microusd"] < strats["strong_only"]["total_cost_microusd"]


@pytest.mark.unit
def test_stats_helpers_edge_cases() -> None:
    assert cohens_kappa([1, 1, 0, 0], [1, 1, 0, 0]) == 1.0
    assert cohens_kappa([1, 1, 1, 1], [1, 1, 0, 0]) == 0.0
    assert is_flaky_outcomes([True, False, True]) is True
    assert is_flaky_outcomes([True, True]) is False
    assert percentiles([]) == {"p50": 0.0, "p95": 0.0, "p99": 0.0}
    mean, lo, hi = bootstrap_confidence_interval([1.0, 1.0, 0.0, 1.0], seed=7)
    assert lo <= mean <= hi
    assert paired_bootstrap_pvalue([1.0] * 30, [0.0] * 30) < 0.01
    assert paired_bootstrap_pvalue([0.5] * 20, [0.5] * 20) == 1.0
