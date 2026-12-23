# ==========================================================
# FILE: alembic/versions/0001_initial_schema.py
# PURPOSE: Initial schema (14 tables, justified indexes, PostgreSQL RLS policies)
# PART OF FLOW: Step 1 of 6 (reproducible DB versioning)
# CALLED BY: `alembic upgrade head` / `alembic downgrade base`
# CALLS: alembic.op, sqlalchemy
# ==========================================================
"""Initial AgentProof schema with indexes and tenant RLS policies.

Revision ID: 0001_initial_schema
Revises: None
Create Date: 2026-12-23 11:45:00
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# ---- SECTION: Tenant-Scoped Tables Eligible for PostgreSQL RLS ----
TENANT_SCOPED_TABLES = [
    "api_keys",
    "agents",
    "traces",
    "spans",
    "budgets",
    "cost_ledger",
    "idempotency_keys",
    "eval_runs",
    "eval_results",
    "judge_reviews",
    "guardrail_events",
    "outbox_events",
    "alert_events",
]


def _enable_postgres_rls() -> None:
    # WHAT: Enables Row-Level Security (RLS) policies on all tenant tables in PostgreSQL.
    # WHY: [SECURITY] Database-level defense in depth—even a missed WHERE clause cannot
    #      leak Tenant A's traces or cost ledger to Tenant B.
    # [EDGE] Skipped on SQLite (local tests) because SQLite has no RLS DDL support.
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    for table in TENANT_SCOPED_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY {table}_tenant_isolation ON {table}
            USING (
                current_setting('app.current_tenant_id', true) IS NULL
                OR current_setting('app.current_tenant_id', true) = ''
                OR tenant_id = current_setting('app.current_tenant_id', true)
            )
            WITH CHECK (
                current_setting('app.current_tenant_id', true) IS NULL
                OR current_setting('app.current_tenant_id', true) = ''
                OR tenant_id = current_setting('app.current_tenant_id', true)
            )
            """
        )


def _disable_postgres_rls() -> None:
    # WHAT: Removes RLS policies cleanly during `alembic downgrade`.
    # WHY: Keeps downgrade/upgrade cycles completely reversible.
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    for table in TENANT_SCOPED_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


def upgrade() -> None:
    # Step 1: Create root `tenants` table
    op.create_table(
        "tenants",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("slug", sa.String(length=64), nullable=False, unique=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_tenants_slug", "tenants", ["slug"], unique=True)

    # Step 2: Create `api_keys` (SHA-256 hashed keys + RBAC roles)
    op.create_table(
        "api_keys",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("key_prefix", sa.String(length=16), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("role", sa.String(length=16), nullable=False, server_default="viewer"),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("role IN ('admin', 'operator', 'viewer')", name="ck_api_keys_role"),
    )
    op.create_index("ix_api_keys_key_hash", "api_keys", ["key_hash"], unique=True)
    op.create_index("ix_api_keys_tenant_active", "api_keys", ["tenant_id", "revoked_at"])

    # Step 3: Create `agents`
    op.create_table(
        "agents",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("default_model", sa.String(length=128), nullable=False, server_default="mock/agentproof-mock-v1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "name", name="uq_agents_tenant_name"),
    )

    # Step 4: Create `traces` (idempotent per tenant + trace_id)
    op.create_table(
        "traces",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_id", sa.String(length=36), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("trace_id", sa.String(length=128), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("language", sa.String(length=32), nullable=False, server_default="en"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="ok"),
        sa.Column("input_redacted", sa.Text(), nullable=False, server_default=""),
        sa.Column("output_redacted", sa.Text(), nullable=False, server_default=""),
        sa.Column("total_cost_microusd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("total_input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_cached_input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_reasoning_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_latency_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("response_snapshot_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "trace_id", name="uq_traces_tenant_trace_id"),
    )
    op.create_index("ix_traces_tenant_created", "traces", ["tenant_id", "created_at"])
    op.create_index("ix_traces_tenant_agent", "traces", ["tenant_id", "agent_id"])

    # Step 5: Create `spans` (OpenTelemetry-style steps inside a trace)
    op.create_table(
        "spans",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("trace_fk", sa.String(length=36), sa.ForeignKey("traces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("span_id", sa.String(length=64), nullable=False),
        sa.Column("parent_span_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("span_type", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="ok"),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cached_input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reasoning_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_microusd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("attributes_json", sa.JSON(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("span_type IN ('llm', 'tool', 'retrieval', 'guardrail')", name="ck_spans_type"),
    )
    op.create_index("ix_spans_trace_started", "spans", ["trace_fk", "started_at"])
    op.create_index("ix_spans_tenant_type", "spans", ["tenant_id", "span_type"])

    # Step 6: Create `budgets` & `cost_ledger` & `idempotency_keys`
    op.create_table(
        "budgets",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("month_key", sa.String(length=7), nullable=False),
        sa.Column("limit_microusd", sa.BigInteger(), nullable=False),
        sa.Column("soft_warn_pct", sa.Integer(), nullable=False, server_default="80"),
        sa.Column("hard_block_pct", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("max_concurrent_runs", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "month_key", name="uq_budgets_tenant_month"),
        sa.CheckConstraint("limit_microusd > 0", name="ck_budgets_limit_positive"),
    )

    op.create_table(
        "cost_ledger",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("month_key", sa.String(length=7), nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("reference_id", sa.String(length=128), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("amount_microusd", sa.BigInteger(), nullable=False),
        sa.Column("is_shadow", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_ledger_tenant_idem"),
        sa.CheckConstraint("amount_microusd >= 0", name="ck_ledger_non_negative"),
    )
    op.create_index("ix_ledger_tenant_month", "cost_ledger", ["tenant_id", "month_key"])

    op.create_table(
        "idempotency_keys",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("request_path", sa.String(length=256), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=False),
        sa.Column("response_body_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("tenant_id", "idempotency_key", "request_path", name="uq_idem_tenant_key_path"),
    )

    # Step 7: Create `eval_runs`, `eval_results`, `judge_reviews`
    op.create_table(
        "eval_runs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_id", sa.String(length=36), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("suite_name", sa.String(length=64), nullable=False),
        sa.Column("dataset_version", sa.String(length=32), nullable=False),
        sa.Column("seed", sa.Integer(), nullable=False, server_default="42"),
        sa.Column("prompt_hash", sa.String(length=64), nullable=False),
        sa.Column("model_id", sa.String(length=128), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False, server_default="replay"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="queued"),
        sa.Column("baseline_run_id", sa.String(length=36), nullable=True),
        sa.Column("cost_microusd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("metrics_json", sa.JSON(), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'blocked')",
            name="ck_eval_runs_status",
        ),
    )
    op.create_index("ix_eval_runs_tenant_suite_created", "eval_runs", ["tenant_id", "suite_name", "created_at"])

    op.create_table(
        "eval_results",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.String(length=36), sa.ForeignKey("eval_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("case_id", sa.String(length=64), nullable=False),
        sa.Column("tags_json", sa.JSON(), nullable=False),
        sa.Column("must_pass", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("passed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("deterministic_score", sa.Float(), nullable=False, server_default="0"),
        sa.Column("judge_scores_json", sa.JSON(), nullable=False),
        sa.Column("ensemble_score", sa.Float(), nullable=True),
        sa.Column("disagreement_flag", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("flaky_runs_json", sa.JSON(), nullable=False),
        sa.Column("is_flaky", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_microusd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("trace_fk", sa.String(length=36), sa.ForeignKey("traces.id", ondelete="SET NULL"), nullable=True),
        sa.Column("output_redacted", sa.Text(), nullable=False, server_default=""),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.UniqueConstraint("run_id", "case_id", name="uq_eval_results_run_case"),
    )
    op.create_index("ix_eval_results_run_passed", "eval_results", ["run_id", "passed"])

    op.create_table(
        "judge_reviews",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.String(length=36), sa.ForeignKey("eval_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("case_id", sa.String(length=64), nullable=False),
        sa.Column("judge_scores_json", sa.JSON(), nullable=False),
        sa.Column("human_label", sa.Integer(), nullable=True),
        sa.Column("reviewer_note", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('pending', 'resolved')", name="ck_judge_reviews_status"),
    )
    op.create_index("ix_judge_reviews_tenant_status", "judge_reviews", ["tenant_id", "status"])

    # Step 8: Create `guardrail_events`, `outbox_events`, `alert_events`
    op.create_table(
        "guardrail_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("trace_fk", sa.String(length=36), sa.ForeignKey("traces.id", ondelete="SET NULL"), nullable=True),
        sa.Column("layer", sa.String(length=24), nullable=False),
        sa.Column("target", sa.String(length=24), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("rule", sa.String(length=64), nullable=False),
        sa.Column("evidence_redacted", sa.Text(), nullable=False, server_default=""),
        sa.Column("attack_category", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("action IN ('allow', 'redact', 'block')", name="ck_guardrail_action"),
    )
    op.create_index("ix_guardrail_tenant_action_created", "guardrail_events", ["tenant_id", "action", "created_at"])

    op.create_table(
        "outbox_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("aggregate_id", sa.String(length=128), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('pending', 'published', 'dlq')", name="ck_outbox_status"),
    )
    op.create_index("ix_outbox_status_retry", "outbox_events", ["status", "next_retry_at"])

    op.create_table(
        "alert_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("alert_type", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False, server_default="warning"),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False, server_default="log"),
        sa.Column("delivered", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_alerts_tenant_type_created", "alert_events", ["tenant_id", "alert_type", "created_at"])

    # Step 9: Enable PostgreSQL RLS policies (no-op on SQLite)
    _enable_postgres_rls()


def downgrade() -> None:
    _disable_postgres_rls()
    for table in (
        "alert_events",
        "outbox_events",
        "guardrail_events",
        "judge_reviews",
        "eval_results",
        "eval_runs",
        "idempotency_keys",
        "cost_ledger",
        "budgets",
        "spans",
        "traces",
        "agents",
        "api_keys",
        "tenants",
    ):
        op.drop_table(table)
