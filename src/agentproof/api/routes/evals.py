# ==========================================================
# FILE: src/agentproof/api/routes/evals.py
# PURPOSE: Async POST /evals (202 Accepted + budget 402/429 guard) & GET /evals endpoints
# PART OF FLOW: Step 5 of 6 (queues background eval jobs cleanly)
# CALLED BY: CLI, dashboard, MCP server, tests
# CALLS: cost/budget.py, workers/tasks.py, services/idempotency.py
# ==========================================================

from __future__ import annotations

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    status,
)
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentproof.agent.support_agent import prompt_hash
from agentproof.config import get_settings
from agentproof.cost.budget import (
    BudgetExceededError,
    ConcurrencyLimitError,
    check_and_warn_budget,
)
from agentproof.db.models import Agent, EvalRun
from agentproof.db.session import get_async_session_factory, get_db_session
from agentproof.schemas.evals import EvalCreateRequest
from agentproof.security.auth import AuthContext, require_role
from agentproof.services.idempotency import (
    IdempotencyConflictError,
    canonical_payload_hash,
    lookup_idempotency_record,
    save_idempotency_record,
)
from agentproof.workers.tasks import execute_eval_run_task

router = APIRouter(prefix="/evals", tags=["evals"])


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def create_eval_run(
    payload: EvalCreateRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_role("operator")),
    session: AsyncSession = Depends(get_db_session),
) -> JSONResponse:
    # WHAT: Checks tenant budget (402) & concurrency (429), creates queued EvalRun, schedules worker, returns 202.
    # WHY: Keeps HTTP fast and guarantees over-budget runs spend $0 and queue 0 jobs!
    req_hash = canonical_payload_hash(payload.model_dump(mode="json"))

    if idempotency_key:
        try:
            existing = await lookup_idempotency_record(
                session, ctx.tenant_id, idempotency_key, "/evals", req_hash
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if existing is not None:
            return JSONResponse(
                status_code=200,
                content=existing.response_body_json,
                headers={"X-Idempotency-Replayed": "true"},
            )

    # Step 1: Enforce exact budget boundary & concurrency cap BEFORE inserting anything!
    try:
        decision = await check_and_warn_budget(
            session=session,
            tenant_id=ctx.tenant_id,
            estimated_microusd=payload.estimated_microusd,
            check_concurrency=True,
            raise_on_block=True,
        )
    except BudgetExceededError as exc:
        return JSONResponse(
            status_code=402,
            content={"detail": str(exc), "boundary_rule": exc.decision.boundary_rule, "spent_microusd": exc.decision.spent_microusd},
        )
    except ConcurrencyLimitError as exc:
        return JSONResponse(status_code=429, content={"detail": str(exc)})

    # Step 2: Resolve/create target agent under caller's tenant.
    agent = await session.scalar(
        select(Agent).where(Agent.tenant_id == ctx.tenant_id, Agent.name == payload.agent_name)
    )
    if agent is None:
        agent = Agent(tenant_id=ctx.tenant_id, name=payload.agent_name, default_model=payload.model_id)
        session.add(agent)
        await session.flush()

    # Step 3: Create queued EvalRun record.
    settings = get_settings()
    provider = payload.model_id.split("/", 1)[0] if "/" in payload.model_id else "mock"
    run = EvalRun(
        tenant_id=ctx.tenant_id,
        agent_id=agent.id,
        suite_name=payload.suite_name,
        dataset_version="v1.0",
        seed=payload.seed,
        prompt_hash=prompt_hash(payload.prompt_version),
        model_id=payload.model_id,
        provider=provider,
        mode=settings.agentproof_mode,
        status="queued",
    )
    session.add(run)
    await session.flush()

    body = {
        "run_id": run.id,
        "status": "queued",
        "suite_name": run.suite_name,
        "prompt_hash": run.prompt_hash,
        "model_id": run.model_id,
        "seed": run.seed,
        "budget_soft_warn": decision.soft_warn_triggered,
    }
    if idempotency_key:
        await save_idempotency_record(
            session, ctx.tenant_id, idempotency_key, "/evals", req_hash, 202, body
        )
    await session.commit()

    # Step 4: Execute off the request path (uses app.state.session_factory override in tests!).
    sf: async_sessionmaker[AsyncSession] = getattr(
        request.app.state, "session_factory", None
    ) or get_async_session_factory()
    background_tasks.add_task(
        execute_eval_run_task,
        sf,
        run.id,
        payload.prompt_version,
        payload.repeat_runs,
        payload.include_calibration,
        payload.max_cases,
    )

    return JSONResponse(status_code=202, content=body)


@router.get("/{run_id}")
async def get_eval_run(
    run_id: str,
    ctx: AuthContext = Depends(require_role("viewer")),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    run = await session.scalar(
        select(EvalRun).where(EvalRun.tenant_id == ctx.tenant_id, EvalRun.id == run_id)
    )
    if run is None:
        raise HTTPException(status_code=404, detail="Eval run not found.")
    return {
        "run_id": run.id,
        "tenant_id": run.tenant_id,
        "suite_name": run.suite_name,
        "dataset_version": run.dataset_version,
        "seed": run.seed,
        "prompt_hash": run.prompt_hash,
        "model_id": run.model_id,
        "status": run.status,
        "cost_microusd": run.cost_microusd,
        "metrics": run.metrics_json,
        "error_message": run.error_message,
        "created_at": run.created_at.isoformat(),
    }


@router.get("")
async def list_eval_runs(
    limit: int = Query(default=20, ge=1, le=100),
    ctx: AuthContext = Depends(require_role("viewer")),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    rows = (
        await session.scalars(
            select(EvalRun)
            .where(EvalRun.tenant_id == ctx.tenant_id)
            .order_by(EvalRun.created_at.desc())
            .limit(limit)
        )
    ).all()
    return {
        "tenant_id": ctx.tenant_id,
        "count": len(rows),
        "items": [
            {
                "run_id": r.id,
                "suite_name": r.suite_name,
                "status": r.status,
                "model_id": r.model_id,
                "pass_rate": (r.metrics_json or {}).get("pass_rate"),
                "cost_microusd": r.cost_microusd,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
    }
