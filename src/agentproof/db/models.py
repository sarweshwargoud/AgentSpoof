# ==========================================================
# FILE: src/agentproof/db/models.py
# PURPOSE: Complete SQLAlchemy 2.0 ORM schema (14 tables, tenant-isolated)
# PART OF FLOW: Step 1 of 6 (foundation persistence model)
# CALLED BY: alembic migrations, services, workers, seed script, tests
# CALLS: sqlalchemy
# ==========================================================

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


# ---- SECTION: Helpers & Declarative Base ----
def utcnow() -> datetime:
    # WHAT: Returns timezone-aware current UTC timestamp.
    # WHY: Naive local times break drift windows when servers run in different regions (IST vs UTC).
    # INPUT -> OUTPUT: () -> datetime(tzinfo=UTC).
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    # WHAT: Generates a string UUIDv4 primary key.
    # WHY: Works identically on both PostgreSQL and SQLite with zero dialect lock-in.
    # INPUT -> OUTPUT: () -> "550e8400-e29b-41d4-a716-446655440000".
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    # Base class registering metadata for Alembic autogenerate & migrations.
    pass


# ---- SECTION: Multi-Tenant Identity & RBAC ----
class Tenant(Base):
    # WHAT: Represents one customer/organization using AgentProof.
    # WHY: Every trace, eval, budget, and guardrail event belongs to exactly one tenant
    #      so Company A (e.g., Swiggy-style team) can NEVER see Company B's data.
    # INPUT -> OUTPUT: row in `tenants` table.
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    api_keys: Mapped[list[ApiKey]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    agents: Mapped[list[Agent]] = relationship(back_populates="tenant", cascade="all, delete-orphan")


class ApiKey(Base):
    # WHAT: Stores SHA-256 hashed API keys with RBAC (Role-Based Access Control) role.
    # WHY: [SECURITY] Storing only the hash means even a leaked DB dump cannot hijack keys.
    #      RBAC limits damage: `viewer` reads reports; `operator` runs evals; `admin` sets budgets.
    # INPUT -> OUTPUT: row in `api_keys` table.
    __tablename__ = "api_keys"
    __table_args__ = (
        CheckConstraint("role IN ('admin', 'operator', 'viewer')", name="ck_api_keys_role"),
        Index("ix_api_keys_tenant_active", "tenant_id", "revoked_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # Short visible prefix (e.g. "ap_admin_ab") helps admins recognize keys without exposing secrets
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="viewer")
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    tenant: Mapped[Tenant] = relationship(back_populates="api_keys")


class Agent(Base):
    # WHAT: An AI agent registered under a tenant (e.g., EN/TE support bot).
    # WHY: Lets one tenant compare multiple agents/prompts cleanly under separate histories.
    # INPUT -> OUTPUT: row in `agents` table.
    __tablename__ = "agents"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_agents_tenant_name"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    default_model: Mapped[str] = mapped_column(String(128), default="mock/agentproof-mock-v1", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    tenant: Mapped[Tenant] = relationship(back_populates="agents")


# ---- SECTION: Traces & OpenTelemetry-Style Spans ----
# Trace = one complete agent run (from user question to final answer).
# Span  = one step inside that run (LLM call, tool call, RAG retrieval, or guardrail check).
class Trace(Base):
    # WHAT: Immutable record of a single agent execution, deduplicated by (tenant_id, trace_id).
    # WHY: [FLOW] If a client retries POST /traces after a timeout, unique constraint +
    #      payload_hash lets us mirror the exact response instead of double-storing or double-billing.
    # INPUT -> OUTPUT: row in `traces` table.
    __tablename__ = "traces"
    __table_args__ = (
        UniqueConstraint("tenant_id", "trace_id", name="uq_traces_tenant_trace_id"),
        Index("ix_traces_tenant_created", "tenant_id", "created_at"),
        Index("ix_traces_tenant_agent", "tenant_id", "agent_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # SHA-256 of canonicalized request JSON -> detects conflicting payload under same trace_id (409)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    language: Mapped[str] = mapped_column(String(32), default="en", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="ok", nullable=False)
    # [SECURITY] Only PII-redacted input/output are ever persisted!
    input_redacted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    output_redacted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # [MONEY] Exact integer micro-dollars rolled up from child spans
    total_cost_microusd: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    total_input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_cached_input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_reasoning_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    # Stored exact API response JSON so idempotent retries can mirror the first response byte-for-byte
    response_snapshot_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    spans: Mapped[list[Span]] = relationship(back_populates="trace", cascade="all, delete-orphan")


class Span(Base):
    # WHAT: One timed step inside a Trace (llm | tool | retrieval | guardrail).
    # WHY: Lets us pinpoint whether latency or cost spikes came from RAG, a slow tool, or the LLM.
    # INPUT -> OUTPUT: row in `spans` table.
    __tablename__ = "spans"
    __table_args__ = (
        CheckConstraint("span_type IN ('llm', 'tool', 'retrieval', 'guardrail')", name="ck_spans_type"),
        Index("ix_spans_trace_started", "trace_fk", "started_at"),
        Index("ix_spans_tenant_type", "tenant_id", "span_type"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    trace_fk: Mapped[str] = mapped_column(ForeignKey("traces.id", ondelete="CASCADE"), nullable=False)
    span_id: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_span_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    span_type: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="ok", nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cached_input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reasoning_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_microusd: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    attributes_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    trace: Mapped[Trace] = relationship(back_populates="spans")


# ---- SECTION: Cost Engine, Budgets & Idempotency ----
class Budget(Base):
    # WHAT: Monthly shadow-dollar spend cap per tenant.
    # WHY: [MONEY] Checked before every eval run; soft warn at 80%, hard HTTP 402 block over 100%.
    # INPUT -> OUTPUT: row in `budgets` table.
    __tablename__ = "budgets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "month_key", name="uq_budgets_tenant_month"),
        CheckConstraint("limit_microusd > 0", name="ck_budgets_limit_positive"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    # Format: "YYYY-MM" e.g. "2026-12"
    month_key: Mapped[str] = mapped_column(String(7), nullable=False)
    limit_microusd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    soft_warn_pct: Mapped[int] = mapped_column(Integer, default=80, nullable=False)
    hard_block_pct: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    max_concurrent_runs: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CostLedger(Base):
    # WHAT: Append-only ledger recording every micro-dollar spent by a tenant.
    # WHY: [MONEY] Just like a bank passbook, you never overwrite a balance—you sum ledger entries.
    #      The unique idempotency_key prevents retries from ever double-charging spend.
    # INPUT -> OUTPUT: row in `cost_ledger` table.
    __tablename__ = "cost_ledger"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_ledger_tenant_idem"),
        Index("ix_ledger_tenant_month", "tenant_id", "month_key"),
        CheckConstraint("amount_microusd >= 0", name="ck_ledger_non_negative"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    month_key: Mapped[str] = mapped_column(String(7), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)  # trace | eval_run | online_judge | router_exp
    reference_id: Mapped[str] = mapped_column(String(128), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_microusd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    is_shadow: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


# Idempotency key = unique header value letting a server recognize a retried request as already done.
# Example: sending POST /evals twice with `Idempotency-Key: abc-123` queues ONE eval, not two.
class IdempotencyRecord(Base):
    # WHAT: Stores outcomes of mutating POST requests keyed by (tenant_id, key, path).
    # WHY: Guarantees every POST endpoint behaves safely under client retries (Stripe pattern).
    # INPUT -> OUTPUT: row in `idempotency_keys` table.
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", "request_path", name="uq_idem_tenant_key_path"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    request_path: Mapped[str] = mapped_column(String(256), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_status: Mapped[int] = mapped_column(Integer, nullable=False)
    response_body_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ---- SECTION: Evaluations, Results & Human Judge Reviews ----
class EvalRun(Base):
    # WHAT: Metadata and rollup summary for one reproducible evaluation run.
    # WHY: Storing seed, prompt_hash, model_id, and dataset_version proves any score can be reproduced.
    # INPUT -> OUTPUT: row in `eval_runs` table.
    __tablename__ = "eval_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'blocked')",
            name="ck_eval_runs_status",
        ),
        Index("ix_eval_runs_tenant_suite_created", "tenant_id", "suite_name", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    suite_name: Mapped[str] = mapped_column(String(64), nullable=False)
    dataset_version: Mapped[str] = mapped_column(String(32), nullable=False)
    seed: Mapped[int] = mapped_column(Integer, default=42, nullable=False)
    prompt_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), default="replay", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    baseline_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    cost_microusd: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    metrics_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    results: Mapped[list[EvalResult]] = relationship(back_populates="run", cascade="all, delete-orphan")


class EvalResult(Base):
    # WHAT: Score and diagnostic record for one golden case inside an EvalRun.
    # WHY: Enables case-by-case regression diffs, per-tag breakdowns, and flaky-case detection.
    # INPUT -> OUTPUT: row in `eval_results` table.
    __tablename__ = "eval_results"
    __table_args__ = (
        UniqueConstraint("run_id", "case_id", name="uq_eval_results_run_case"),
        Index("ix_eval_results_run_passed", "run_id", "passed"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    run_id: Mapped[str] = mapped_column(ForeignKey("eval_runs.id", ondelete="CASCADE"), nullable=False)
    case_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tags_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    must_pass: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    deterministic_score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    judge_scores_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    ensemble_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    disagreement_flag: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    flaky_runs_json: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    is_flaky: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_microusd: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    trace_fk: Mapped[str | None] = mapped_column(ForeignKey("traces.id", ondelete="SET NULL"), nullable=True)
    output_redacted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    run: Mapped[EvalRun] = relationship(back_populates="results")


class JudgeReview(Base):
    # WHAT: Queue of cases where Gemini and Groq judges disagreed, awaiting human label.
    # WHY: Feeds real human labels back into Cohen's kappa calibration over time.
    # INPUT -> OUTPUT: row in `judge_reviews` table.
    __tablename__ = "judge_reviews"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'resolved')", name="ck_judge_reviews_status"),
        Index("ix_judge_reviews_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    run_id: Mapped[str] = mapped_column(ForeignKey("eval_runs.id", ondelete="CASCADE"), nullable=False)
    case_id: Mapped[str] = mapped_column(String(64), nullable=False)
    judge_scores_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    human_label: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 0=fail, 1=pass
    reviewer_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ---- SECTION: Guardrail Events, Outbox Pattern & Alerts ----
class GuardrailEvent(Base):
    # WHAT: Audit record of every guardrail decision (allow, redact, or block).
    # WHY: [SECURITY] Compliance audits and attack-spike monitors need immutable proof of
    #      WHY a message or poisoned tool output was blocked, with zero raw PII stored.
    # INPUT -> OUTPUT: row in `guardrail_events` table.
    __tablename__ = "guardrail_events"
    __table_args__ = (
        CheckConstraint("action IN ('allow', 'redact', 'block')", name="ck_guardrail_action"),
        Index("ix_guardrail_tenant_action_created", "tenant_id", "action", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    trace_fk: Mapped[str | None] = mapped_column(ForeignKey("traces.id", ondelete="SET NULL"), nullable=True)
    layer: Mapped[str] = mapped_column(String(24), nullable=False)  # rules | pii | classifier | output
    target: Mapped[str] = mapped_column(String(24), nullable=False)  # input | tool_output | rag_doc | output
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    rule: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_redacted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    attack_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


# Outbox pattern = save an event row in the SAME DB transaction as the business write;
# a background worker publishes it later. Prevents "DB saved, webhook/queue lost" bugs!
class OutboxEvent(Base):
    # WHAT: Transactional outbox table with retry counter and Dead-Letter Queue (DLQ) status.
    # WHY: Ensures budget alerts, eval-queued notifications, and drift alerts never vanish if Redis hiccups.
    # INPUT -> OUTPUT: row in `outbox_events` table.
    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'published', 'dlq')", name="ck_outbox_status"),
        Index("ix_outbox_status_retry", "status", "next_retry_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AlertEvent(Base):
    # WHAT: Historical log of emitted alerts (budget 80%, drift drop, attack spike, worker failure).
    # WHY: Powers the dashboard alert feed and prevents spamming duplicate alerts every minute.
    # INPUT -> OUTPUT: row in `alert_events` table.
    __tablename__ = "alert_events"
    __table_args__ = (
        Index("ix_alerts_tenant_type_created", "tenant_id", "alert_type", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    alert_type: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), default="warning", nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(String(32), default="log", nullable=False)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
