# ==========================================================
# FILE: src/agentproof/api/routes/budgets.py
# PURPOSE: Monthly tenant budget view, admin update, and boundary dry-run check API
# PART OF FLOW: Step 2 of 6 (cost governance HTTP surface)
# CALLED BY: CLI, dashboard, acceptance probe #4
# CALLS: cost/budget.py, security/auth.py
# ==========================================================

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.config import load_gate_config
from agentproof.cost.budget import check_and_warn_budget, get_monthly_spend_microusd
from agentproof.db.models import Budget, utcnow
from agentproof.db.session import get_db_session
from agentproof.schemas.budgets import (
    BudgetCheckRequest,
    BudgetStatusResponse,
    BudgetUpdateRequest,
)
from agentproof.security.auth import AuthContext, require_role

router = APIRouter(prefix="/budgets", tags=["budgets"])

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _validate_month_key(month_key: str) -> None:
    # [EDGE] Validate YYYY-MM format strictly so bad URLs return 422, never silent zero sums.
    if not _MONTH_RE.match(month_key):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="month_key must match YYYY-MM (e.g. '2026-12').",
        )


@router.get("/{month_key}", response_model=BudgetStatusResponse)
async def get_budget_status(
    month_key: str,
    ctx: AuthContext = Depends(require_role("viewer")),
    session: AsyncSession = Depends(get_db_session),
) -> BudgetStatusResponse:
    # WHAT: Returns tenant monthly spend, remaining micro-dollars, and cap rules.
    # WHY: Gives operators live spend visibility before triggering large eval suites.
    _validate_month_key(month_key)
    gate = load_gate_config()
    budget = await session.scalar(
        select(Budget).where(Budget.tenant_id == ctx.tenant_id, Budget.month_key == month_key)
    )
    limit = budget.limit_microusd if budget else gate.budget.default_monthly_limit_microusd
    soft_pct = budget.soft_warn_pct if budget else gate.budget.soft_warn_pct
    hard_pct = budget.hard_block_pct if budget else gate.budget.hard_block_pct
    max_conc = budget.max_concurrent_runs if budget else gate.budget.max_concurrent_eval_runs
    spent = await get_monthly_spend_microusd(session, ctx.tenant_id, month_key)
    remaining = max(0, limit - spent)
    utilization = round((spent / limit) * 100.0, 2) if limit > 0 else 0.0

    return BudgetStatusResponse(
        tenant_id=ctx.tenant_id,
        month_key=month_key,
        spent_microusd=spent,
        limit_microusd=limit,
        remaining_microusd=remaining,
        utilization_pct=utilization,
        soft_warn_pct=soft_pct,
        hard_block_pct=hard_pct,
        max_concurrent_runs=max_conc,
        boundary_rule="ALLOW if (spent + estimated) <= limit; BLOCK (402) if > limit",
    )


@router.put("/{month_key}", response_model=BudgetStatusResponse)
async def upsert_budget(
    month_key: str,
    payload: BudgetUpdateRequest,
    ctx: AuthContext = Depends(require_role("admin")),
    session: AsyncSession = Depends(get_db_session),
) -> BudgetStatusResponse:
    # WHAT: Admin-only endpoint to create/update a tenant's monthly budget cap.
    # WHY: [SECURITY] Only `admin` keys can raise spend limits (prevents operator self-raise).
    _validate_month_key(month_key)
    if payload.soft_warn_pct >= payload.hard_block_pct:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="soft_warn_pct must be strictly less than hard_block_pct.",
        )

    budget = await session.scalar(
        select(Budget).where(Budget.tenant_id == ctx.tenant_id, Budget.month_key == month_key)
    )
    if budget is None:
        budget = Budget(
            tenant_id=ctx.tenant_id,
            month_key=month_key,
            limit_microusd=payload.limit_microusd,
            soft_warn_pct=payload.soft_warn_pct,
            hard_block_pct=payload.hard_block_pct,
            max_concurrent_runs=payload.max_concurrent_runs,
            updated_at=utcnow(),
        )
        session.add(budget)
    else:
        budget.limit_microusd = payload.limit_microusd
        budget.soft_warn_pct = payload.soft_warn_pct
        budget.hard_block_pct = payload.hard_block_pct
        budget.max_concurrent_runs = payload.max_concurrent_runs
        budget.updated_at = utcnow()
    await session.commit()

    return await get_budget_status(month_key=month_key, ctx=ctx, session=session)


@router.post("/{month_key}/check")
async def check_budget_boundary(
    month_key: str,
    payload: BudgetCheckRequest,
    ctx: AuthContext = Depends(require_role("operator")),
    session: AsyncSession = Depends(get_db_session),
) -> JSONResponse:
    # WHAT: Evaluates whether an estimated cost fits inside the tenant's monthly budget.
    # WHY: Exposes the exact 80% warning / 100% 402 / concurrency 429 boundary rule directly.
    _validate_month_key(month_key)
    decision = await check_and_warn_budget(
        session=session,
        tenant_id=ctx.tenant_id,
        estimated_microusd=payload.estimated_microusd,
        month_key=month_key,
        check_concurrency=payload.check_concurrency,
        raise_on_block=False,
    )
    # Persist any 80% soft warning outbox event emitted during the check
    if decision.soft_warn_triggered:
        await session.commit()

    return JSONResponse(
        status_code=decision.status_code,
        content={
            "allowed": decision.allowed,
            "status_code": decision.status_code,
            "month_key": decision.month_key,
            "spent_microusd": decision.spent_microusd,
            "estimated_microusd": decision.estimated_microusd,
            "projected_microusd": decision.projected_microusd,
            "limit_microusd": decision.limit_microusd,
            "soft_warn_triggered": decision.soft_warn_triggered,
            "boundary_rule": decision.boundary_rule,
            "message": decision.message,
        },
    )
