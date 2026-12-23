# ==========================================================
# FILE: src/agentproof/services/outbox.py
# PURPOSE: Transactional outbox writer (reliable events in the same DB commit)
# PART OF FLOW: Step 2 of 6 (Phase 5 worker dispatches pending rows + DLQ)
# CALLED BY: services/traces.py, cost/budget.py, evals/runner.py
# CALLS: agentproof.db.models.OutboxEvent
# ==========================================================

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.db.models import OutboxEvent, utcnow


async def enqueue_outbox_event(
    session: AsyncSession,
    tenant_id: str,
    event_type: str,
    aggregate_id: str,
    payload: dict[str, Any],
) -> OutboxEvent:
    # WHAT: Adds a pending OutboxEvent to the CALLER's active DB transaction.
    # WHY: Avoids the dual-write bug (e.g. trace committed to DB, then Redis crashes
    #      and the alert/event is lost forever). Same commit = guaranteed delivery!
    # INPUT -> OUTPUT: (session, tid, "trace.ingested", trace_id, dict) -> OutboxEvent.
    event = OutboxEvent(
        tenant_id=tenant_id,
        event_type=event_type,
        aggregate_id=aggregate_id,
        payload_json=payload,
        status="pending",
        attempts=0,
        next_retry_at=utcnow(),
    )
    session.add(event)
    return event
