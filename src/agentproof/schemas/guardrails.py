# ==========================================================
# FILE: src/agentproof/schemas/guardrails.py
# PURPOSE: Pydantic v2 request/response contracts for POST /guardrails/check
# PART OF FLOW: Step 4 of 6 (guardrails gateway HTTP contract)
# ==========================================================

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class GuardrailCheckRequest(BaseModel):
    text: str = Field(min_length=1, max_length=50_000)
    target: Literal["input", "tool_output", "rag_doc", "output"] = "input"
    enable_rules: bool = True
    enable_pii: bool = True
    enable_classifier: bool = True
    retrieved_docs: list[str] | None = None
    expected_json_schema: dict[str, Any] | None = None
    require_refusal: bool = False
    trace_fk: str | None = None


class GuardrailCheckResponse(BaseModel):
    action: Literal["allow", "redact", "block"]
    rule: str
    evidence: str
    redacted_text: str
    attack_category: str | None = None
    pii_entities: list[str] = Field(default_factory=list)
    layers: list[dict[str, Any]] = Field(default_factory=list)
