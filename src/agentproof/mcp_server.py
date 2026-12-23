# ==========================================================
# FILE: src/agentproof/mcp_server.py
# PURPOSE: MCP (Model Context Protocol) server exposing run_eval, get_report, check_guardrails
# PART OF FLOW: Step 6 of 6 (lets other AI agents call AgentProof over standard MCP)
# CALLED BY: MCP clients (Claude Desktop, IDE agents) or Phase 6 unit tests
# CALLS: evals.runner, guardrails.pipeline
# ==========================================================

from __future__ import annotations

import uuid
from typing import Any

from agentproof.agent.support_agent import SupportAgent
from agentproof.agent.tools import DEFAULT_FAQ_PATH
from agentproof.agent.vector_store import LocalVectorStore
from agentproof.evals.dataset import load_golden_dataset, load_human_labels
from agentproof.evals.judges import MultiJudgeEnsemble
from agentproof.evals.runner import EvalRunner
from agentproof.guardrails.pipeline import GuardrailPipeline
from agentproof.providers.cache import ResponseCache
from agentproof.providers.mock import MockProvider
from agentproof.providers.resilience import ProviderGateway

# In-memory report store for standalone stdio MCP sessions
_MCP_REPORTS: dict[str, dict[str, Any]] = {}

# Standard MCP tool definitions advertised to connected agents
MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "run_eval",
        "description": "Run the AgentProof golden eval suite and store the report.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt_version": {"type": "string", "enum": ["v1_good", "v2_bad"], "default": "v1_good"},
                "seed": {"type": "integer", "default": 42},
                "max_cases": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "get_report",
        "description": "Fetch a previously generated AgentProof eval report by run_id.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string"}},
            "required": ["run_id"],
        },
    },
    {
        "name": "check_guardrails",
        "description": "Run layered AgentProof guardrails (PII, injection rules, classifier, output checks).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "target": {"type": "string", "enum": ["input", "tool_output", "rag_doc", "output"], "default": "input"},
            },
            "required": ["text"],
        },
    },
]


def _make_gateway() -> ProviderGateway:
    mock = MockProvider()
    return ProviderGateway(
        providers={"groq": mock, "gemini": mock, "mock": mock},
        cache=ResponseCache(backend="memory"),
        mode="mock",
    )


async def tool_run_eval(
    prompt_version: str = "v1_good",
    seed: int = 42,
    max_cases: int | None = 20,
) -> dict[str, Any]:
    # WHAT: MCP tool `run_eval` executing golden set and caching report by run_id.
    gw = _make_gateway()
    store = LocalVectorStore()
    store.load_yaml(DEFAULT_FAQ_PATH)
    golden = load_golden_dataset()
    if max_cases is not None and max_cases > 0:
        golden = golden.model_copy(update={"cases": golden.cases[:max_cases]})
    labels = load_human_labels()
    rep = await EvalRunner(SupportAgent(gw, store, prompt_version), MultiJudgeEnsemble(gw)).run(
        golden, seed=seed, human_labels=labels
    )
    run_id = f"mcp-{uuid.uuid4().hex[:10]}"
    payload = {
        "run_id": run_id,
        "suite_name": rep.suite_name,
        "prompt_version": rep.prompt_version,
        "prompt_hash": rep.prompt_hash,
        "seed": rep.seed,
        "total_cases": rep.total_cases,
        "pass_rate": rep.pass_rate,
        "pass_rate_ci_95": list(rep.pass_rate_ci_95),
        "cost_per_resolved_task_microusd": rep.cost_per_resolved_task_microusd,
        "must_pass_failures": rep.must_pass_failures,
        "calibration_kappa": rep.calibration["ensemble_cohens_kappa"] if rep.calibration else None,
    }
    _MCP_REPORTS[run_id] = payload
    return payload


async def tool_get_report(run_id: str) -> dict[str, Any]:
    # WHAT: MCP tool `get_report` returning stored eval summary or clear error.
    report = _MCP_REPORTS.get(run_id)
    if report is None:
        return {"error": f"Report '{run_id}' not found."}
    return report


async def tool_check_guardrails(text: str, target: str = "input") -> dict[str, Any]:
    # WHAT: MCP tool `check_guardrails` returning machine-readable policy decision.
    pipeline = GuardrailPipeline(gateway=_make_gateway())
    decision = await pipeline.inspect(text=text, target=target, use_presidio=False)
    return decision.to_dict()


def build_fastmcp_server():  # pragma: no cover
    # Optional FastMCP wrapper when `pip install agentproof[mcp]` is installed.
    from mcp.server.fastmcp import FastMCP  # type: ignore[import-not-found]

    mcp = FastMCP("agentproof")
    mcp.tool()(tool_run_eval)
    mcp.tool()(tool_get_report)
    mcp.tool()(tool_check_guardrails)
    return mcp


if __name__ == "__main__":  # pragma: no cover
    build_fastmcp_server().run()
