# ==========================================================
# FILE: src/agentproof/schemas/budgets.py
# PURPOSE: Pydantic v2 contracts for tenant monthly budget endpoints
# PART OF FLOW: Step 2 of 6 (cost governance API contracts)
# CALLED BY: api/routes/budgets.py
# CALLS: pydantic
# ==========================================================

from __future__ import annotations

from pydantic import BaseModel, Field


class BudgetUpdateRequest(BaseModel):
    # WHAT: Admin request to set/update a tenant's monthly cap (integer micro-dollars).
    # WHY: [MONEY] Rejects floats/negatives cleanly with 422 before hitting the DB.
    limit_microusd: int = Field(gt=0)
    soft_warn_pct: int = Field(default=80, ge=1, le=99)
    hard_block_pct: int = Field(default=100, ge=2, le=100)
    max_concurrent_runs: int = Field(default=2, ge=1, le=50)


class BudgetStatusResponse(BaseModel):
    # WHAT: Current monthly spend & cap status for a tenant.
    tenant_id: str
    month_key: str
    spent_microusd: int
    limit_microusd: int
    remaining_microusd: int
    utilization_pct: float
    soft_warn_pct: int
    hard_block_pct: int
    max_concurrent_runs: int
    boundary_rule: str


class BudgetCheckRequest(BaseModel):
    # WHAT: Pre-flight dry-run estimate to verify boundary behavior (ALLOW vs 402 vs 429).
    estimated_microusd: int = Field(ge=0)
    check_concurrency: bool = True


class BudgetCheckResponse(BaseModel):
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
