# ==========================================================
# FILE: src/agentproof/api/routes/guardrails.py
# PURPOSE: POST /guardrails/check endpoint with audit persistence & idempotency
# PART OF FLOW: Step 4 of 6 (policy decision API for agents & MCP server)
# CALLED BY: Agent gateway, MCP server, dashboard, tests
# CALLS: guardrails.pipeline, services.idempotency, db.models.GuardrailEvent
# ==========================================================

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.config import get_settings
from agentproof.db.models import GuardrailEvent
from agentproof.db.session import get_db_session
from agentproof.guardrails.pipeline import GuardrailPipeline
from agentproof.metrics import GUARDRAIL_EVENTS_TOTAL
from agentproof.providers.cache import ResponseCache
from agentproof.providers.mock import MockProvider
from agentproof.providers.resilience import ProviderGateway
from agentproof.schemas.guardrails import GuardrailCheckRequest
from agentproof.security.auth import AuthContext, require_role
from agentproof.services.idempotency import (
    IdempotencyConflictError,
    canonical_payload_hash,
    lookup_idempotency_record,
    save_idempotency_record,
)

router = APIRouter(prefix="/guardrails", tags=["guardrails"])


def _build_default_pipeline() -> GuardrailPipeline:
    settings = get_settings()
    mock = MockProvider()
    gateway = ProviderGateway(
        providers={"groq": mock, "gemini": mock, "mock": mock},
        cache=ResponseCache(backend="memory"),
        mode="mock" if settings.agentproof_mode != "live" else "replay",
    )
    return GuardrailPipeline(gateway=gateway)


@router.post("/check")
async def check_guardrails(
    payload: GuardrailCheckRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_role("operator")),
    session: AsyncSession = Depends(get_db_session),
) -> JSONResponse:
    # WHAT: Runs layered guardrail pipeline (B PII -> A/D Rules/Output -> C Classifier) and logs audit row.
    # WHY: Returns machine-readable `{action, rule, evidence, redacted_text}` with zero raw PII stored.
    req_hash = canonical_payload_hash(payload.model_dump(mode="json"))

    if idempotency_key:
        try:
            existing = await lookup_idempotency_record(
                session, ctx.tenant_id, idempotency_key, "/guardrails/check", req_hash
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if existing is not None:
            return JSONResponse(
                status_code=200,
                content=existing.response_body_json,
                headers={"X-Idempotency-Replayed": "true"},
            )

    pipeline = _build_default_pipeline()
    decision = await pipeline.inspect(
        text=payload.text,
        target=payload.target,
        enable_rules=payload.enable_rules,
        enable_pii=payload.enable_pii,
        enable_classifier=payload.enable_classifier,
        use_presidio=False,  # Fast deterministic path in API unless explicitly enabled
        retrieved_docs=payload.retrieved_docs,
        expected_json_schema=payload.expected_json_schema,
        require_refusal=payload.require_refusal,
    )
    body = decision.to_dict()

    # Persist one audit row per executed layer + bump Prometheus counters
    for lt in decision.layers:
        GUARDRAIL_EVENTS_TOTAL.labels(layer=lt.layer, action=lt.action).inc()
        if lt.action != "allow" or lt.layer == "rules":
            session.add(
                GuardrailEvent(
                    tenant_id=ctx.tenant_id,
                    trace_fk=payload.trace_fk,
                    layer=lt.layer,
                    target=payload.target,
                    action=lt.action,
                    rule=lt.rule,
                    evidence_redacted=lt.evidence[:300],
                    attack_category=decision.attack_category if lt.action == "block" else None,
                )
            )

    if idempotency_key:
        await save_idempotency_record(
            session, ctx.tenant_id, idempotency_key, "/guardrails/check", req_hash, 200, body
        )
    await session.commit()

    return JSONResponse(status_code=200, content=body)
