# ==========================================================
# FILE: src/agentproof/workers/tasks.py
# PURPOSE: Background task handlers (eval runs, outbox relay w/ DLQ, online drift judge)
# PART OF FLOW: Step 5 of 6 (reliable off-request-path jobs with retries & alerts)
# CALLED BY: arq_worker.py, api/routes/evals.py (BackgroundTasks fallback), tests
# CALLS: evals.runner, services.monitoring, services.outbox, db.models
# ==========================================================

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentproof.agent.support_agent import SupportAgent
from agentproof.agent.tools import DEFAULT_FAQ_PATH
from agentproof.agent.vector_store import LocalVectorStore
from agentproof.cost.budget import current_month_key
from agentproof.db.models import (
    CostLedger,
    EvalResult,
    EvalRun,
    JudgeReview,
    OutboxEvent,
    utcnow,
)
from agentproof.evals.dataset import load_golden_dataset, load_human_labels
from agentproof.evals.judges import MultiJudgeEnsemble
from agentproof.evals.runner import EvalRunner
from agentproof.providers.cache import ResponseCache
from agentproof.providers.mock import MockProvider
from agentproof.providers.resilience import ProviderGateway
from agentproof.services.monitoring import detect_drift_and_alert, send_alert
from agentproof.services.outbox import enqueue_outbox_event


def _default_gateway(mode: str = "mock") -> ProviderGateway:
    mock = MockProvider()
    return ProviderGateway(
        providers={"groq": mock, "gemini": mock, "mock": mock},
        cache=ResponseCache(backend="memory"),
        mode="mock" if mode != "live" else "replay",
    )


async def execute_eval_run_task(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    prompt_version: str = "v1_good",
    repeat_runs: int = 1,
    include_calibration: bool = True,
    max_cases: int | None = None,
) -> dict[str, Any]:
    # WHAT: Runs one queued EvalRun off the HTTP request path, saves results, ledger & outbox.
    # WHY: 84 golden cases × 2 judges can take seconds/minutes on free tiers; returning 202
    #      and executing in a background worker prevents HTTP timeouts!
    async with session_factory() as session:
        run = await session.scalar(select(EvalRun).where(EvalRun.id == run_id))
        if run is None:
            return {"status": "missing", "run_id": run_id}

        run.status = "running"
        run.started_at = utcnow()
        await session.commit()

        try:
            # Step 1: Load golden set (+ optional 30-label calibration set)
            golden = load_golden_dataset()
            if max_cases is not None and max_cases > 0:
                golden = golden.model_copy(update={"cases": golden.cases[:max_cases]})
            human_labels = load_human_labels() if include_calibration else None

            # Step 2: Execute EvalRunner
            gw = _default_gateway(mode=run.mode)
            store = LocalVectorStore()
            store.load_yaml(DEFAULT_FAQ_PATH)
            agent = SupportAgent(gw, vector_store=store, prompt_version=prompt_version)
            ensemble = MultiJudgeEnsemble(gw)
            report = await EvalRunner(agent, ensemble).run(
                golden,
                seed=run.seed,
                repeat_runs=repeat_runs,
                human_labels=human_labels,
                model_override=run.model_id,
            )

            # Step 3: Persist per-case results + route disagreements to human review queue!
            for c in report.cases:
                session.add(
                    EvalResult(
                        tenant_id=run.tenant_id,
                        run_id=run.id,
                        case_id=c.case_id,
                        tags_json=c.tags,
                        must_pass=c.must_pass,
                        passed=c.passed,
                        deterministic_score=c.deterministic_score,
                        judge_scores_json=c.judge_scores,
                        ensemble_score=c.ensemble_score,
                        disagreement_flag=c.disagreement_flag,
                        flaky_runs_json=c.flaky_runs,
                        is_flaky=c.is_flaky,
                        latency_ms=c.latency_ms,
                        cost_microusd=c.cost_microusd,
                        output_redacted=c.output_text[:2000],
                        failure_reason="; ".join(c.failure_reasons) if c.failure_reasons else None,
                    )
                )
                if c.disagreement_flag:
                    session.add(
                        JudgeReview(
                            tenant_id=run.tenant_id,
                            run_id=run.id,
                            case_id=c.case_id,
                            judge_scores_json=c.judge_scores,
                            status="pending",
                        )
                    )

            # Step 4: Finalize EvalRun summary + append idempotent CostLedger row + outbox event
            run.status = "completed"
            run.cost_microusd = report.total_cost_microusd
            run.finished_at = utcnow()
            run.metrics_json = {
                "pass_rate": report.pass_rate,
                "pass_rate_ci_95": list(report.pass_rate_ci_95),
                "must_pass_failures": report.must_pass_failures,
                "flaky_rate": report.flaky_rate,
                "cost_per_resolved_task_microusd": report.cost_per_resolved_task_microusd,
                "latency_ms": report.latency_ms,
                "inter_judge_agreement": report.inter_judge_agreement,
                "disagreement_count": report.disagreement_count,
                "calibration": report.calibration,
                "per_tag_breakdown": report.per_tag_breakdown,
            }
            session.add(
                CostLedger(
                    tenant_id=run.tenant_id,
                    month_key=current_month_key(),
                    idempotency_key=f"eval:{run.id}",
                    source="eval_run",
                    reference_id=run.id,
                    model=run.model_id,
                    amount_microusd=report.total_cost_microusd,
                    is_shadow=True,
                )
            )
            await enqueue_outbox_event(
                session=session,
                tenant_id=run.tenant_id,
                event_type="eval.completed",
                aggregate_id=run.id,
                payload={
                    "run_id": run.id,
                    "pass_rate": report.pass_rate,
                    "cost_microusd": report.total_cost_microusd,
                },
            )
            await session.commit()
            return {"status": "completed", "run_id": run.id, "pass_rate": report.pass_rate}

        except Exception as exc:
            await session.rollback()
            failed_run = await session.scalar(select(EvalRun).where(EvalRun.id == run_id))
            if failed_run is not None:
                failed_run.status = "failed"
                failed_run.error_message = f"{type(exc).__name__}: {exc}"[:500]
                failed_run.finished_at = utcnow()
                await send_alert(
                    session=session,
                    tenant_id=failed_run.tenant_id,
                    alert_type="worker_eval_failure",
                    severity="critical",
                    message=f"Eval run {run_id} failed: {type(exc).__name__}",
                    metadata={"run_id": run_id},
                )
                await session.commit()
            return {"status": "failed", "run_id": run_id, "error": type(exc).__name__}


async def dispatch_outbox_batch(
    session_factory: async_sessionmaker[AsyncSession],
    dispatcher: Callable[[OutboxEvent], Awaitable[None]] | None = None,
    max_attempts: int = 3,
    batch_size: int = 25,
) -> dict[str, int]:
    # WHAT: Publishes pending OutboxEvents with retry backoff and moves poison messages to DLQ.
    # WHY: DLQ (Dead-Letter Queue) isolates repeatedly failing events so they stop blocking the queue
    #      and trigger an operator alert instead of vanishing silently!
    published = retried = dlq = 0
    now = utcnow()

    async with session_factory() as session:
        events = (
            await session.scalars(
                select(OutboxEvent)
                .where(OutboxEvent.status == "pending", OutboxEvent.next_retry_at <= now)
                .order_by(OutboxEvent.created_at.asc())
                .limit(batch_size)
            )
        ).all()

        for evt in events:
            try:
                if dispatcher is not None:
                    await dispatcher(evt)
                evt.status = "published"
                evt.published_at = utcnow()
                evt.attempts += 1
                published += 1
            except Exception as exc:
                evt.attempts += 1
                evt.last_error = f"{type(exc).__name__}: {exc}"[:300]
                if evt.attempts >= max_attempts:
                    evt.status = "dlq"
                    dlq += 1
                    await send_alert(
                        session=session,
                        tenant_id=evt.tenant_id,
                        alert_type="outbox_dlq",
                        severity="critical",
                        message=f"Outbox event {evt.id} ({evt.event_type}) moved to DLQ after {evt.attempts} attempts.",
                        metadata={"event_id": evt.id, "event_type": evt.event_type},
                    )
                else:
                    # Exponential backoff in seconds: 5s, 10s, 20s...
                    evt.next_retry_at = utcnow() + timedelta(seconds=5 * (2 ** (evt.attempts - 1)))
                    retried += 1

        await session.commit()

    return {"published": published, "retried": retried, "dlq": dlq}


async def online_judge_and_drift_check(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    query: str,
    output_text: str,
    expected_keywords: list[str],
    history_scores: list[float],
    baseline_mean: float = 0.90,
) -> dict[str, Any]:
    # WHAT: Scores a sampled live trace asynchronously and checks rolling drift.
    # WHY: Catches production regressions without slowing down live customer responses!
    gw = _default_gateway(mode="mock")
    judgment = await MultiJudgeEnsemble(gw).score(query, output_text, expected_keywords)
    new_history = [*history_scores, judgment.ensemble_score]

    async with session_factory() as session:
        drifted = await detect_drift_and_alert(session, tenant_id, new_history, baseline_mean)
        await session.commit()

    return {
        "ensemble_score": judgment.ensemble_score,
        "drift_detected": drifted,
        "history_len": len(new_history),
    }
