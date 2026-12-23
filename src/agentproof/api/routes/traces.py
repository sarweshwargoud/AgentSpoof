# ==========================================================
# FILE: src/agentproof/api/routes/traces.py
# PURPOSE: Idempotent POST /traces and tenant-isolated GET /traces endpoints
# PART OF FLOW: Step 2 of 6 (agent trace ingestion gateway)
# CALLED BY: Agent under test, eval runner, load tests, dashboard
# CALLS: services.traces, services.idempotency, security.auth
# ==========================================================

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.cost.pricing import UnknownModelError
from agentproof.db.models import Trace
from agentproof.db.session import get_db_session
from agentproof.schemas.traces import TraceCreateRequest
from agentproof.security.auth import AuthContext, require_role
from agentproof.services.idempotency import (
    IdempotencyConflictError,
    canonical_payload_hash,
    lookup_idempotency_record,
    save_idempotency_record,
)
from agentproof.services.traces import TraceConflictError, ingest_trace

router = APIRouter(prefix="/traces", tags=["traces"])


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_trace(
    payload: TraceCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_role("operator")),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    # WHAT: Ingests an agent run with idempotency on BOTH trace_id and optional Idempotency-Key.
    # WHY: [FLOW] Retries mirror the exact first response (200 + X-Idempotency-Replayed: true);
    #      conflicting payloads under the same ID return 409 Conflict; unknown model returns 422.
    # INPUT -> OUTPUT: TraceCreateRequest -> 201 (new) | 200 (replayed) | 409 (conflict) | 422.
    request_hash = canonical_payload_hash(payload.model_dump(mode="json"))

    # Step 1: Honor optional Idempotency-Key header across POST /traces too.
    if idempotency_key:
        try:
            existing_idem = await lookup_idempotency_record(
                session=session,
                tenant_id=ctx.tenant_id,
                idempotency_key=idempotency_key,
                request_path="/traces",
                request_hash=request_hash,
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if existing_idem is not None:
            return JSONResponse(
                status_code=200,
                content=existing_idem.response_body_json,
                headers={"X-Idempotency-Replayed": "true"},
            )

    # Step 2: Execute atomic trace ingestion + cost ledger + outbox write.
    try:
        result = await ingest_trace(session=session, tenant_id=ctx.tenant_id, payload=payload)
    except TraceConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except UnknownModelError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    # Step 3: Persist Idempotency-Key record if supplied on a fresh trace insert.
    if idempotency_key and not result.replayed:
        await save_idempotency_record(
            session=session,
            tenant_id=ctx.tenant_id,
            idempotency_key=idempotency_key,
            request_path="/traces",
            request_hash=request_hash,
            response_status=result.status_code,
            response_body=result.response_body,
        )
        await session.commit()

    headers = {"X-Idempotency-Replayed": "true"} if result.replayed else {}
    return JSONResponse(status_code=result.status_code, content=result.response_body, headers=headers)


@router.get("/{trace_id}")
async def get_trace(
    trace_id: str,
    ctx: AuthContext = Depends(require_role("viewer")),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    # WHAT: Fetches a single trace + spans strictly scoped to the caller's tenant.
    # WHY: [SECURITY] Tenant B querying Tenant A's trace_id receives 404 (never leaks existence).
    trace = await session.scalar(
        select(Trace).where(Trace.tenant_id == ctx.tenant_id, Trace.trace_id == trace_id)
    )
    if trace is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trace not found.")
    return trace.response_snapshot_json


@router.get("")
async def list_traces(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthContext = Depends(require_role("viewer")),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    # WHAT: Lists recent traces belonging strictly to the caller's tenant.
    # WHY: Powers the dashboard trace explorer and online monitoring views safely.
    rows = (
        await session.scalars(
            select(Trace)
            .where(Trace.tenant_id == ctx.tenant_id)
            .order_by(Trace.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return {
        "tenant_id": ctx.tenant_id,
        "count": len(rows),
        "items": [r.response_snapshot_json for r in rows],
    }
