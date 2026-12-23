# ==========================================================
# FILE: src/agentproof/services/reports.py
# PURPOSE: Run report builder (JSON/Markdown) & dashboard summary aggregations
# PART OF FLOW: Step 5 of 6 (powers GET /reports, dashboard UI & MCP server)
# CALLED BY: api/routes/reports.py, mcp_server.py, dashboard/app.py
# CALLS: db/models.py
# ==========================================================

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.db.models import (
    AlertEvent,
    CostLedger,
    EvalResult,
    EvalRun,
    GuardrailEvent,
    JudgeReview,
    OutboxEvent,
)


async def build_run_report(
    session: AsyncSession, tenant_id: str, run_id: str
) -> dict[str, Any] | None:
    # WHAT: Builds full tenant-scoped evaluation report including failing cases & metrics.
    run = await session.scalar(
        select(EvalRun).where(EvalRun.tenant_id == tenant_id, EvalRun.id == run_id)
    )
    if run is None:
        return None

    results = (
        await session.scalars(
            select(EvalResult).where(EvalResult.tenant_id == tenant_id, EvalResult.run_id == run_id)
        )
    ).all()
    failing = [
        {
            "case_id": r.case_id,
            "must_pass": r.must_pass,
            "deterministic_score": r.deterministic_score,
            "ensemble_score": r.ensemble_score,
            "failure_reason": r.failure_reason,
            "tags": r.tags_json,
        }
        for r in results
        if not r.passed
    ]

    return {
        "run_id": run.id,
        "tenant_id": run.tenant_id,
        "suite_name": run.suite_name,
        "dataset_version": run.dataset_version,
        "seed": run.seed,
        "prompt_hash": run.prompt_hash,
        "model_id": run.model_id,
        "provider": run.provider,
        "mode": run.mode,
        "status": run.status,
        "cost_microusd": run.cost_microusd,
        "metrics": run.metrics_json,
        "total_results": len(results),
        "failing_cases": failing,
        "created_at": run.created_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


def render_run_markdown(report: dict[str, Any]) -> str:
    m = report.get("metrics") or {}
    lines = [
        f"# AgentProof Eval Report — `{report['run_id']}`",
        "",
        f"- **Suite:** `{report['suite_name']}` (`{report['dataset_version']}`)",
        f"- **Status:** `{report['status']}` | **Mode:** `{report['mode']}` | **Seed:** `{report['seed']}`",
        f"- **Model:** `{report['model_id']}` | **Prompt Hash:** `{report['prompt_hash']}`",
        f"- **Pass Rate:** `{m.get('pass_rate', 0.0)}` | **95% CI:** `{m.get('pass_rate_ci_95', [])}`",
        f"- **Total Cost (micro-USD):** `{report['cost_microusd']}` | **Cost / Resolved:** `{m.get('cost_per_resolved_task_microusd', 0)}`",
        f"- **Inter-Judge Agreement:** `{m.get('inter_judge_agreement', 'n/a')}`",
        "",
        f"## Failing Cases ({len(report.get('failing_cases', []))})",
    ]
    for fc in report.get("failing_cases", [])[:20]:
        lines.append(f"- `{fc['case_id']}` (must_pass={fc['must_pass']}): {fc['failure_reason']}")
    if not report.get("failing_cases"):
        lines.append("- None!")
    return "\n".join(lines) + "\n"


async def build_dashboard_summary(session: AsyncSession, tenant_id: str) -> dict[str, Any]:
    # WHAT: Returns one tenant-isolated snapshot powering every Streamlit dashboard panel.
    runs = (
        await session.scalars(
            select(EvalRun)
            .where(EvalRun.tenant_id == tenant_id)
            .order_by(EvalRun.created_at.desc())
            .limit(20)
        )
    ).all()

    run_rows = [
        {
            "run_id": r.id,
            "suite_name": r.suite_name,
            "status": r.status,
            "model_id": r.model_id,
            "prompt_hash": r.prompt_hash,
            "cost_microusd": r.cost_microusd,
            "pass_rate": (r.metrics_json or {}).get("pass_rate"),
            "inter_judge_agreement": (r.metrics_json or {}).get("inter_judge_agreement"),
            "created_at": r.created_at.isoformat(),
        }
        for r in runs
    ]

    # Cost trends grouped by month_key & source
    cost_rows = (
        await session.execute(
            select(
                CostLedger.month_key,
                CostLedger.source,
                func.sum(CostLedger.amount_microusd),
            )
            .where(CostLedger.tenant_id == tenant_id)
            .group_by(CostLedger.month_key, CostLedger.source)
            .order_by(CostLedger.month_key.desc())
        )
    ).all()
    cost_trends = [
        {"month_key": m, "source": s, "total_microusd": int(t or 0)} for m, s, t in cost_rows
    ]

    # Guardrail blocks grouped by attack_category
    gr_rows = (
        await session.execute(
            select(
                GuardrailEvent.action,
                GuardrailEvent.attack_category,
                func.count(GuardrailEvent.id),
            )
            .where(GuardrailEvent.tenant_id == tenant_id)
            .group_by(GuardrailEvent.action, GuardrailEvent.attack_category)
        )
    ).all()
    guardrails = [
        {"action": a, "attack_category": c or "none", "count": int(n)} for a, c, n in gr_rows
    ]

    # Failing cases from latest completed run
    failing_cases: list[dict[str, Any]] = []
    latest_completed = next((r for r in runs if r.status == "completed"), None)
    if latest_completed is not None:
        fails = (
            await session.scalars(
                select(EvalResult)
                .where(
                    EvalResult.tenant_id == tenant_id,
                    EvalResult.run_id == latest_completed.id,
                    EvalResult.passed.is_(False),
                )
                .limit(25)
            )
        ).all()
        failing_cases = [
            {
                "case_id": f.case_id,
                "must_pass": f.must_pass,
                "failure_reason": f.failure_reason,
                "tags": f.tags_json,
            }
            for f in fails
        ]

    # Pending reviews + DLQ count + recent alerts
    pending_reviews = int(
        (
            await session.scalar(
                select(func.count(JudgeReview.id)).where(
                    JudgeReview.tenant_id == tenant_id,
                    JudgeReview.status == "pending",
                )
            )
        )
        or 0
    )
    dlq_count = int(
        (
            await session.scalar(
                select(func.count(OutboxEvent.id)).where(
                    OutboxEvent.tenant_id == tenant_id,
                    OutboxEvent.status == "dlq",
                )
            )
        )
        or 0
    )
    alerts = (
        await session.scalars(
            select(AlertEvent)
            .where(AlertEvent.tenant_id == tenant_id)
            .order_by(AlertEvent.created_at.desc())
            .limit(15)
        )
    ).all()

    return {
        "tenant_id": tenant_id,
        "runs": run_rows,
        "failing_cases": failing_cases,
        "cost_trends": cost_trends,
        "guardrail_summary": guardrails,
        "pending_judge_reviews": pending_reviews,
        "outbox_dlq_count": dlq_count,
        "alerts": [
            {
                "id": a.id,
                "alert_type": a.alert_type,
                "severity": a.severity,
                "message": a.message,
                "channel": a.channel,
                "created_at": a.created_at.isoformat(),
            }
            for a in alerts
        ],
    }
