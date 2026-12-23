# ==========================================================
# FILE: src/agentproof/schemas/traces.py
# PURPOSE: Strict Pydantic v2 contracts for POST /traces and GET /traces
# PART OF FLOW: Step 2 of 6 (validates tokens, span types & sizes at HTTP boundary)
# CALLED BY: api/routes/traces.py, services/traces.py
# CALLS: pydantic
# ==========================================================

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class SpanIn(BaseModel):
    # WHAT: Input contract for one span step inside an agent trace.
    # WHY: Strict validation guarantees bad input yields clean 422, never 500 or negative spend.
    # INPUT -> OUTPUT: JSON object -> validated SpanIn.
    span_id: str = Field(min_length=1, max_length=64)
    parent_span_id: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    span_type: Literal["llm", "tool", "retrieval", "guardrail"]
    provider: str | None = Field(default=None, max_length=32)
    model: str | None = Field(default=None, max_length=128)
    status: Literal["ok", "error", "blocked"] = "ok"
    # Fresh non-cached input tokens
    input_tokens: int = Field(default=0, ge=0)
    # Cached input tokens (billed at cheaper rate in pricing.yaml)
    cached_input_tokens: int = Field(default=0, ge=0)
    # Visible output tokens
    output_tokens: int = Field(default=0, ge=0)
    # Hidden reasoning/thinking tokens (billed as output tokens)
    reasoning_tokens: int = Field(default=0, ge=0)
    latency_ms: int = Field(default=0, ge=0)
    attributes: dict[str, Any] = Field(default_factory=dict)


class TraceCreateRequest(BaseModel):
    # WHAT: Input contract for POST /traces (idempotent agent run ingestion).
    # WHY: Enforces non-empty trace_id, bounded span count, and clean status literals.
    # INPUT -> OUTPUT: JSON body -> validated TraceCreateRequest.
    trace_id: str = Field(min_length=1, max_length=128)
    agent_name: str = Field(default="support-bot-en-te", min_length=1, max_length=128)
    language: str = Field(default="en", min_length=2, max_length=32)
    status: Literal["ok", "error", "blocked"] = "ok"
    input_text: str = Field(default="", max_length=50_000)
    output_text: str = Field(default="", max_length=50_000)
    spans: list[SpanIn] = Field(default_factory=list, max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SpanOut(BaseModel):
    # WHAT: Serialized span returned by GET / POST /traces.
    # WHY: Exposes exact calculated integer micro-dollar cost per step.
    span_id: str
    parent_span_id: str | None
    name: str
    span_type: str
    provider: str | None
    model: str | None
    status: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    cost_microusd: int
    latency_ms: int
    attributes: dict[str, Any]


class TraceOut(BaseModel):
    # WHAT: Serialized trace returned by POST /traces and GET /traces/{trace_id}.
    # WHY: Exact snapshot is saved so idempotent retries mirror this response identically.
    id: str
    tenant_id: str
    agent_id: str
    trace_id: str
    payload_hash: str
    language: str
    status: str
    input_redacted: str
    output_redacted: str
    total_cost_microusd: int
    total_input_tokens: int
    total_cached_input_tokens: int
    total_output_tokens: int
    total_reasoning_tokens: int
    total_latency_ms: int
    spans: list[SpanOut]
    pii_redacted_types: list[str] = Field(default_factory=list)
    created_at: datetime
