# ==========================================================
# FILE: src/agentproof/schemas/evals.py
# PURPOSE: Pydantic v2 contracts for POST /evals & judge review submissions
# PART OF FLOW: Step 5 of 6 (async eval queue & human review API contracts)
# ==========================================================

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class EvalCreateRequest(BaseModel):
    agent_name: str = Field(default="support-bot-en-te", min_length=1, max_length=128)
    suite_name: str = Field(default="support", min_length=1, max_length=64)
    prompt_version: Literal["v1_good", "v2_bad"] = "v1_good"
    model_id: str = Field(default="mock/agentproof-mock-v1", min_length=1, max_length=128)
    seed: int = Field(default=42, ge=0)
    repeat_runs: int = Field(default=1, ge=1, le=5)
    estimated_microusd: int = Field(default=5_000, ge=0)
    include_calibration: bool = False
    max_cases: int | None = Field(default=None, ge=1, le=200)


class ReviewSubmitRequest(BaseModel):
    human_label: int = Field(ge=0, le=1)
    reviewer_note: str = Field(default="", max_length=500)
