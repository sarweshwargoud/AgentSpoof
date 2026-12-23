# ==========================================================
# FILE: src/agentproof/services/traces.py
# PURPOSE: Atomic, idempotent trace ingestion + PII scrubbing + exact cost rollup
# PART OF FLOW: Step 2 of 6 (core ingestion pipeline behind POST /traces)
# CALLED BY: api/routes/traces.py, evals/runner.py, loadtests
# CALLS: logging.scrub_pii_and_secrets, cost/pricing.py, services/outbox.py, db/models
# ==========================================================

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.cost.budget import current_month_key
from agentproof.cost.pricing import PricingCalculator, UnknownModelError
from agentproof.db.models import Agent, CostLedger, Span, Trace, utcnow
from agentproof.logging import get_logger, scrub_pii_and_secrets
from agentproof.metrics import (
    COST_MICROUSD_TOTAL,
    TRACES_CONFLICT_TOTAL,
    TRACES_DEDUPLICATED_TOTAL,
    TRACES_INGESTED_TOTAL,
)
from agentproof.schemas.traces import TraceCreateRequest
from agentproof.services.idempotency import canonical_payload_hash
from agentproof.services.outbox import enqueue_outbox_event

logger = get_logger(__name__)


class TraceConflictError(Exception):
    # Raised when same (tenant_id, trace_id) arrives with a DIFFERENT payload (HTTP 409).
    pass


@dataclass(frozen=True)
class TraceIngestResult:
    # WHAT: Outcome returned to POST /traces route handler.
    # WHY: Separates fresh insert (201) from mirrored idempotent retry (200 + header).
    response_body: dict[str, Any]
    replayed: bool
    status_code: int


def _scrub_attributes(attrs: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    # WHAT: Redacts PII/secrets from string values inside span attributes dict.
    # WHY: [SECURITY] Attackers often hide Aadhaar/email inside tool args or RAG snippets.
    safe: dict[str, Any] = {}
    hits: list[str] = []
    for k, v in attrs.items():
        if isinstance(v, str):
            cleaned, found = scrub_pii_and_secrets(v)
            safe[k] = cleaned
            hits.extend(found)
        else:
            safe[k] = v
    return safe, hits


async def _get_or_create_agent(session: AsyncSession, tenant_id: str, agent_name: str) -> Agent:
    # WHAT: Finds the named agent under this tenant or creates it automatically.
    # WHY: Makes onboarding frictionless while keeping agents strictly scoped per tenant.
    agent = await session.scalar(
        select(Agent).where(Agent.tenant_id == tenant_id, Agent.name == agent_name)
    )
    if agent is None:
        agent = Agent(tenant_id=tenant_id, name=agent_name)
        session.add(agent)
        await session.flush()
    return agent


async def ingest_trace(
    session: AsyncSession,
    tenant_id: str,
    payload: TraceCreateRequest,
    calculator: PricingCalculator | None = None,
) -> TraceIngestResult:
    # WHAT: Stores a trace + ordered spans + cost ledger entry atomically and idempotently.
    # WHY: [FLOW] Core contract (PDF Section 5.1):
    #      - New trace_id -> insert once, return 201 Created.
    #      - Same trace_id + same payload -> mirror exact first response, 0 new rows, return 200.
    #      - Same trace_id + different payload -> return 409 Conflict.
    #      - Handles concurrent double-submit races via DB UNIQUE constraint + re-read!
    # INPUT -> OUTPUT: (session, tenant_id, TraceCreateRequest) -> TraceIngestResult.
    calc = calculator or PricingCalculator()
    payload_dict = payload.model_dump(mode="json")
    payload_hash = canonical_payload_hash(payload_dict)

    # Step 1: Fast-path dedupe check for existing (tenant_id, trace_id).
    existing = await session.scalar(
        select(Trace).where(Trace.tenant_id == tenant_id, Trace.trace_id == payload.trace_id)
    )
    if existing is not None:
        if existing.payload_hash != payload_hash:
            TRACES_CONFLICT_TOTAL.labels(tenant_id=tenant_id).inc()
            raise TraceConflictError(
                f"Trace '{payload.trace_id}' already exists with a different payload."
            )
        TRACES_DEDUPLICATED_TOTAL.labels(tenant_id=tenant_id).inc()
        return TraceIngestResult(
            response_body=existing.response_snapshot_json,
            replayed=True,
            status_code=200,
        )

    # Step 2: Scrub PII and secrets BEFORE saving anything to DB or logs.
    input_redacted, in_hits = scrub_pii_and_secrets(payload.input_text)
    output_redacted, out_hits = scrub_pii_and_secrets(payload.output_text)
    all_pii_hits = sorted(set(in_hits + out_hits))

    # Step 3: Compute exact integer micro-dollar cost for each span and roll up totals.
    total_cost = 0
    total_in = 0
    total_cached = 0
    total_out = 0
    total_reason = 0
    total_latency = 0
    span_models: list[Span] = []
    span_outputs: list[dict[str, Any]] = []
    dominant_model = "unknown"

    for s in payload.spans:
        span_cost = 0
        # Only bill LLM spans that specify a model; tool/retrieval/guardrail spans stay 0 unless modeled
        if s.model and (
            s.input_tokens or s.cached_input_tokens or s.output_tokens or s.reasoning_tokens
        ):
            breakdown = calc.compute_cost(
                model=s.model,
                input_tokens=s.input_tokens,
                cached_input_tokens=s.cached_input_tokens,
                output_tokens=s.output_tokens,
                reasoning_tokens=s.reasoning_tokens,
            )
            span_cost = breakdown.total_microusd
            dominant_model = s.model
        elif s.model and s.model in calc.config.models:
            dominant_model = s.model
        elif s.model and s.span_type == "llm":
            raise UnknownModelError(f"Model '{s.model}' is not pinned in config/pricing.yaml.")

        safe_attrs, attr_hits = _scrub_attributes(s.attributes)
        all_pii_hits = sorted(set(all_pii_hits + attr_hits))

        total_cost += span_cost
        total_in += s.input_tokens
        total_cached += s.cached_input_tokens
        total_out += s.output_tokens
        total_reason += s.reasoning_tokens
        total_latency += s.latency_ms

        span_models.append(
            Span(
                tenant_id=tenant_id,
                span_id=s.span_id,
                parent_span_id=s.parent_span_id,
                name=s.name,
                span_type=s.span_type,
                provider=s.provider,
                model=s.model,
                status=s.status,
                input_tokens=s.input_tokens,
                cached_input_tokens=s.cached_input_tokens,
                output_tokens=s.output_tokens,
                reasoning_tokens=s.reasoning_tokens,
                cost_microusd=span_cost,
                latency_ms=s.latency_ms,
                attributes_json=safe_attrs,
                started_at=utcnow(),
            )
        )
        span_outputs.append(
            {
                "span_id": s.span_id,
                "parent_span_id": s.parent_span_id,
                "name": s.name,
                "span_type": s.span_type,
                "provider": s.provider,
                "model": s.model,
                "status": s.status,
                "input_tokens": s.input_tokens,
                "cached_input_tokens": s.cached_input_tokens,
                "output_tokens": s.output_tokens,
                "reasoning_tokens": s.reasoning_tokens,
                "cost_microusd": span_cost,
                "latency_ms": s.latency_ms,
                "attributes": safe_attrs,
            }
        )

    # Step 4: Resolve/create agent and build Trace + snapshot response body.
    agent = await _get_or_create_agent(session, tenant_id, payload.agent_name)
    created_at = utcnow()
    trace = Trace(
        tenant_id=tenant_id,
        agent_id=agent.id,
        trace_id=payload.trace_id,
        payload_hash=payload_hash,
        language=payload.language,
        status=payload.status,
        input_redacted=input_redacted,
        output_redacted=output_redacted,
        total_cost_microusd=total_cost,
        total_input_tokens=total_in,
        total_cached_input_tokens=total_cached,
        total_output_tokens=total_out,
        total_reasoning_tokens=total_reason,
        total_latency_ms=total_latency,
        metadata_json=payload.metadata,
        created_at=created_at,
    )
    session.add(trace)

    # Step 5: Flush inside try/except so concurrent double-submits race safely on UNIQUE constraint.
    try:
        await session.flush()

        for sm in span_models:
            sm.trace_fk = trace.id
            session.add(sm)

        response_body = {
            "id": trace.id,
            "tenant_id": tenant_id,
            "agent_id": agent.id,
            "trace_id": payload.trace_id,
            "payload_hash": payload_hash,
            "language": payload.language,
            "status": payload.status,
            "input_redacted": input_redacted,
            "output_redacted": output_redacted,
            "total_cost_microusd": total_cost,
            "total_input_tokens": total_in,
            "total_cached_input_tokens": total_cached,
            "total_output_tokens": total_out,
            "total_reasoning_tokens": total_reason,
            "total_latency_ms": total_latency,
            "spans": span_outputs,
            "pii_redacted_types": all_pii_hits,
            "created_at": created_at.isoformat(),
        }
        trace.response_snapshot_json = response_body

        # Step 6: Record append-only cost ledger + transactional outbox event in SAME commit.
        mkey = current_month_key()
        session.add(
            CostLedger(
                tenant_id=tenant_id,
                month_key=mkey,
                idempotency_key=f"trace:{payload.trace_id}",
                source="trace",
                reference_id=trace.id,
                model=dominant_model,
                amount_microusd=total_cost,
                is_shadow=True,
            )
        )
        await enqueue_outbox_event(
            session=session,
            tenant_id=tenant_id,
            event_type="trace.ingested",
            aggregate_id=payload.trace_id,
            payload={
                "trace_fk": trace.id,
                "trace_id": payload.trace_id,
                "total_cost_microusd": total_cost,
                "language": payload.language,
                "status": payload.status,
            },
        )
        await session.commit()

    except IntegrityError:
        # [EDGE] Two identical requests hit POST /traces at the exact same microsecond.
        # Roll back the loser and mirror the winner's stored snapshot (or 409 if conflicting!).
        await session.rollback()
        winner = await session.scalar(
            select(Trace).where(Trace.tenant_id == tenant_id, Trace.trace_id == payload.trace_id)
        )
        if winner is None:
            raise
        if winner.payload_hash != payload_hash:
            TRACES_CONFLICT_TOTAL.labels(tenant_id=tenant_id).inc()
            raise TraceConflictError(
                f"Trace '{payload.trace_id}' already exists with a different payload."
            ) from None
        TRACES_DEDUPLICATED_TOTAL.labels(tenant_id=tenant_id).inc()
        return TraceIngestResult(
            response_body=winner.response_snapshot_json,
            replayed=True,
            status_code=200,
        )

    # Step 7: Update Prometheus metrics and emit PII-safe structured log line.
    TRACES_INGESTED_TOTAL.labels(tenant_id=tenant_id).inc()
    if total_cost > 0:
        COST_MICROUSD_TOTAL.labels(tenant_id=tenant_id, source="trace").inc(total_cost)

    logger.info(
        "trace_ingested",
        extra={
            "trace_id": payload.trace_id,
            "tenant_id": tenant_id,
            "fields": {
                "cost_microusd": total_cost,
                "span_count": len(span_models),
                "pii_redacted_types": all_pii_hits,
            },
        },
    )

    return TraceIngestResult(response_body=response_body, replayed=False, status_code=201)
