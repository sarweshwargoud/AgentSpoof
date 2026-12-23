# ==========================================================
# FILE: src/agentproof/cli.py
# PURPOSE: Typer CLI (`agentproof run --suite support --baseline main`)
# PART OF FLOW: Step 6 of 6 (local & GitHub Actions regression gate)
# CALLED BY: terminal, GitHub Actions `.github/workflows/ci-regression.yml`
# CALLS: evals.runner, evals.compare, guardrails.pipeline, cost.router
# ==========================================================

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import typer
import yaml

from agentproof.agent.support_agent import SupportAgent
from agentproof.agent.tools import DEFAULT_FAQ_PATH
from agentproof.agent.vector_store import LocalVectorStore
from agentproof.config import PROJECT_ROOT
from agentproof.cost.router import run_model_router_experiment
from agentproof.evals.compare import compare_runs, render_markdown_diff
from agentproof.evals.dataset import load_golden_dataset, load_human_labels
from agentproof.evals.judges import MultiJudgeEnsemble
from agentproof.evals.runner import EvalRunner
from agentproof.guardrails.pipeline import GuardrailPipeline, evaluate_redteam
from agentproof.providers.cache import ResponseCache
from agentproof.providers.mock import MockProvider
from agentproof.providers.replay import CassetteStore
from agentproof.providers.resilience import ProviderGateway

app = typer.Typer(
    name="agentproof",
    help="Eval, Guardrail & Cost Gateway CLI for Production AI Agents",
    add_completion=False,
)


def _build_gateway(mode: str = "replay") -> ProviderGateway:
    mock = MockProvider()
    cassette_path = PROJECT_ROOT / "datasets" / "cassettes" / "support_v1.json"
    return ProviderGateway(
        providers={"groq": mock, "gemini": mock, "mock": mock},
        cache=ResponseCache(backend="memory"),
        cassette=CassetteStore(cassette_path) if mode == "replay" else None,
        mode=mode,
    )


@app.command()
def run(
    suite: str = typer.Option("support", "--suite", help="Golden eval suite name"),
    baseline: str = typer.Option("main", "--baseline", help="Baseline ref/prompt label"),
    prompt_version: str = typer.Option("v1_good", "--prompt", help="Candidate prompt (v1_good | v2_bad)"),
    seed: int = typer.Option(42, "--seed", help="Reproducible RNG seed"),
    mode: str = typer.Option("replay", "--mode", help="replay | mock | live"),
    output_md: Path | None = typer.Option(None, "--output-md", help="Write Markdown diff report to path"),
) -> None:
    # WHAT: Runs baseline vs candidate golden eval and exits 0 (PASS) or 1 (FAIL regression).
    # WHY: [FLOW] Core CI contract (PDF Section 5.5): bad prompts break the PR build automatically!
    async def _exec():
        gw = _build_gateway(mode="mock" if mode == "mock" else "replay")
        store = LocalVectorStore()
        store.load_yaml(DEFAULT_FAQ_PATH)
        golden = load_golden_dataset()
        labels = load_human_labels()
        ensemble = MultiJudgeEnsemble(gw)

        base_rep = await EvalRunner(SupportAgent(gw, store, "v1_good"), ensemble).run(
            golden, seed=seed, human_labels=labels
        )
        cand_rep = await EvalRunner(SupportAgent(gw, store, prompt_version), ensemble).run(
            golden, seed=seed, human_labels=labels
        )
        diff = compare_runs(base_rep, cand_rep)
        md = render_markdown_diff(base_rep, cand_rep, diff)
        return diff, md

    diff, md = asyncio.run(_exec())
    typer.echo(md)
    if output_md is not None:
        output_md.parent.mkdir(parents=True, exist_ok=True)
        output_md.write_text(md, encoding="utf-8")
    raise typer.Exit(code=diff.exit_code)


@app.command()
def redteam() -> None:
    # WHAT: Runs the 64-attack + 64-benign red-team suite and prints ASR/FPR JSON.
    async def _exec():
        gw = _build_gateway(mode="mock")
        attacks = yaml.safe_load(
            (PROJECT_ROOT / "datasets" / "redteam_attacks_v1.yaml").read_text(encoding="utf-8")
        )["attacks"]
        benign = yaml.safe_load(
            (PROJECT_ROOT / "datasets" / "redteam_benign_v1.yaml").read_text(encoding="utf-8")
        )["benign"]
        return await evaluate_redteam(GuardrailPipeline(gw), attacks, benign)

    report = asyncio.run(_exec())
    typer.echo(json.dumps(report, indent=2))


@app.command()
def router(
    threshold: float = typer.Option(0.80, "--threshold", help="Confidence escalation threshold"),
) -> None:
    # WHAT: Runs cheap-first model router experiment and prints cost vs pass-rate chart.
    async def _exec():
        gw = _build_gateway(mode="mock")
        store = LocalVectorStore()
        store.load_yaml(DEFAULT_FAQ_PATH)
        golden = load_golden_dataset()
        return await run_model_router_experiment(
            SupportAgent(gw, store, "v1_good"),
            golden,
            escalation_threshold=threshold,
        )

    res = asyncio.run(_exec())
    typer.echo(res["ascii_chart"])
    typer.echo(f"Savings vs strong-only: {res['savings_vs_strong_pct']}%")


if __name__ == "__main__":
    app()
