# ==========================================================
# FILE: src/agentproof/cost/budget.py
# PURPOSE: Monthly tenant budget guard (80% soft warn, exact 100% 402/429 boundary)
# PART OF FLOW: Step 2 of 6 (prevents overspend before eval runs or metered ops)
# CALLED BY: api/routes/budgets.py, evals/runner.py, tests
# CALLS: agentproof.db.models, agentproof.services.outbox, agentproof.metrics
# ==========================================================

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.config import load_gate_config
from agentproof.db.models import AlertEvent, Budget, CostLedger, EvalRun
from agentproof.metrics import BUDGET_BLOCKS_TOTAL
from agentproof.services.outbox import enqueue_outbox_event


class BudgetExceededError(Exception):
    # Raised when projected spend exceeds tenant monthly limit (maps to HTTP 402).
    def __init__(self, message: str, decision: BudgetDecision) -> None:
        super().__init__(message)
        self.decision = decision


class ConcurrencyLimitError(Exception):
    # Raised when active eval runs >= max_concurrent_runs (maps to HTTP 429).
    def __init__(self, message: str) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class BudgetDecision:
    # WHAT: Machine-readable result of a tenant budget boundary check.
    # WHY: [MONEY] Clearly explains WHY a run was allowed, warned (80%), or blocked (402).
    # INPUT -> OUTPUT: returned by check_and_warn_budget().
    allowed: bool
    status_code: int
    month_key: str
    spent_microusd: int
    estimated_microusd: int
    projected_microusd: int
    limit_microusd: int
    soft_warn_triggered: bool
    boundary_rule: str
    message: str


def current_month_key() -> str:
    # WHAT: Returns current UTC month key "YYYY-MM".
    # WHY: Keeps budget windows consistent across timezones (IST vs UTC).
    return datetime.now(timezone.utc).strftime("%Y-%m")


async def get_monthly_spend_microusd(
    session: AsyncSession, tenant_id: str, month_key: str
) -> int:
    # WHAT: Sums immutable cost_ledger entries for a tenant + month.
    # WHY: [MONEY] Bank-passbook design: single source of truth, zero balance drift.
    # INPUT -> OUTPUT: (session, tid, "2026-12") -> exact integer micro-dollars.
    total = await session.scalar(
        select(func.coalesce(func.sum(CostLedger.amount_microusd), 0)).where(
            CostLedger.tenant_id == tenant_id,
            CostLedger.month_key == month_key,
        )
    )
    return int(total or 0)


async def get_active_eval_run_count(session: AsyncSession, tenant_id: str) -> int:
    # WHAT: Counts queued/running eval runs for a tenant.
    # WHY: Caps parallel eval jobs so one tenant cannot exhaust Groq/Gemini free-tier RPM.
    count = await session.scalar(
        select(func.count(EvalRun.id)).where(
            EvalRun.tenant_id == tenant_id,
            EvalRun.status.in_(["queued", "running"]),
        )
    )
    return int(count or 0)


async def check_and_warn_budget(
    session: AsyncSession,
    tenant_id: str,
    estimated_microusd: int,
    month_key: str | None = None,
    check_concurrency: bool = True,
    raise_on_block: bool = True,
) -> BudgetDecision:
    # WHAT: Enforces the exact documented budget boundary rule and 80% soft alert.
    # WHY: [MONEY] Protects tenants from runaway loops; blocked runs spend $0!
    # EXACT BOUNDARY RULE (documented in docs/DESIGN.md & config/gate.yaml):
    #   ALLOW  if (spent + estimated) <= limit_microusd
    #   BLOCK  if (spent + estimated) >  limit_microusd  -> HTTP 402
    #   WARN   if (spent + estimated) * 100 >= limit * soft_warn_pct (and allowed)
    # INPUT -> OUTPUT: (session, tid, est_microusd) -> BudgetDecision (or raises 402/429).
    if estimated_microusd < 0:
        raise ValueError("estimated_microusd cannot be negative.")

    gate = load_gate_config()
    mkey = month_key or current_month_key()

    # Step 1: Load tenant budget row (fall back to configured defaults if none set yet).
    budget = await session.scalar(
        select(Budget).where(Budget.tenant_id == tenant_id, Budget.month_key == mkey)
    )
    limit = budget.limit_microusd if budget else gate.budget.default_monthly_limit_microusd
    soft_pct = budget.soft_warn_pct if budget else gate.budget.soft_warn_pct
    max_concurrent = budget.max_concurrent_runs if budget else gate.budget.max_concurrent_eval_runs

    # Step 2: Check concurrency cap first -> HTTP 429 if saturated.
    if check_concurrency:
        active_runs = await get_active_eval_run_count(session, tenant_id)
        if active_runs >= max_concurrent:
            BUDGET_BLOCKS_TOTAL.labels(tenant_id=tenant_id, status_code="429").inc()
            msg = (
                f"Concurrency limit reached: {active_runs}/{max_concurrent} eval runs active. "
                "Wait for an active run to finish before starting another."
            )
            if raise_on_block:
                raise ConcurrencyLimitError(msg)
            return BudgetDecision(
                allowed=False,
                status_code=429,
                month_key=mkey,
                spent_microusd=await get_monthly_spend_microusd(session, tenant_id, mkey),
                estimated_microusd=estimated_microusd,
                projected_microusd=0,
                limit_microusd=limit,
                soft_warn_triggered=False,
                boundary_rule="active_runs < max_concurrent_runs",
                message=msg,
            )

    # Step 3: Compute exact integer spend + projected total.
    spent = await get_monthly_spend_microusd(session, tenant_id, mkey)
    projected = spent + estimated_microusd
    boundary_rule = "ALLOW if (spent + estimated) <= limit; BLOCK (402) if > limit"

    # Step 4: Hard block if even 1 micro-dollar over limit -> HTTP 402, spend NOTHING.
    if projected > limit:
        BUDGET_BLOCKS_TOTAL.labels(tenant_id=tenant_id, status_code="402").inc()
        msg = (
            f"Monthly budget exceeded for {mkey}: spent={spent} + estimated={estimated_microusd} "
            f"= {projected} > limit={limit} micro-dollars. Nothing was spent."
        )
        decision = BudgetDecision(
            allowed=False,
            status_code=402,
            month_key=mkey,
            spent_microusd=spent,
            estimated_microusd=estimated_microusd,
            projected_microusd=projected,
            limit_microusd=limit,
            soft_warn_triggered=False,
            boundary_rule=boundary_rule,
            message=msg,
        )
        if raise_on_block:
            raise BudgetExceededError(msg, decision)
        return decision

    # Step 5: Soft warning at >= 80% using exact integer cross-multiplication (zero float!).
    soft_warn = projected * 100 >= limit * soft_pct
    if soft_warn:
        warn_msg = (
            f"Budget soft warning ({soft_pct}% threshold) for {mkey}: "
            f"projected={projected}/{limit} micro-dollars."
        )
        await enqueue_outbox_event(
            session=session,
            tenant_id=tenant_id,
            event_type="budget.soft_warning",
            aggregate_id=f"{tenant_id}:{mkey}",
            payload={
                "month_key": mkey,
                "spent_microusd": spent,
                "estimated_microusd": estimated_microusd,
                "projected_microusd": projected,
                "limit_microusd": limit,
                "soft_warn_pct": soft_pct,
            },
        )
        session.add(
            AlertEvent(
                tenant_id=tenant_id,
                alert_type="budget_soft_warning",
                severity="warning",
                message=warn_msg,
                channel="log",
                delivered=False,
                metadata_json={"month_key": mkey, "projected_microusd": projected, "limit_microusd": limit},
            )
        )

    return BudgetDecision(
        allowed=True,
        status_code=200,
        month_key=mkey,
        spent_microusd=spent,
        estimated_microusd=estimated_microusd,
        projected_microusd=projected,
        limit_microusd=limit,
        soft_warn_triggered=soft_warn,
        boundary_rule=boundary_rule,
        message="Within monthly budget." if not soft_warn else f"Allowed (crossed {soft_pct}% soft warning).",
    )
