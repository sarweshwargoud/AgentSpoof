# ==========================================================
# FILE: src/agentproof/services/idempotency.py
# PURPOSE: Canonical payload hashing & Idempotency-Key persistence for POST routes
# PART OF FLOW: Step 2 of 6 (safe retries without duplicate side effects)
# CALLED BY: services/traces.py, api/routes/*
# CALLS: hashlib, json, agentproof.db.models.IdempotencyRecord
# ==========================================================

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.db.models import IdempotencyRecord


class IdempotencyConflictError(Exception):
    # Raised when the same Idempotency-Key is reused with a DIFFERENT request body (HTTP 409).
    pass


def canonical_payload_hash(payload: dict[str, Any]) -> str:
    # WHAT: Produces a deterministic SHA-256 hash of any JSON-compatible dict.
    # WHY: {"a":1,"b":2} and {"b": 2, "a": 1} are logically identical requests;
    #      sorting keys + stripping spaces guarantees they produce the EXACT same hash.
    # INPUT -> OUTPUT: {"b": 2, "a": 1} -> 64-char hex SHA-256 string.
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


async def lookup_idempotency_record(
    session: AsyncSession,
    tenant_id: str,
    idempotency_key: str,
    request_path: str,
    request_hash: str,
) -> IdempotencyRecord | None:
    # WHAT: Checks if `(tenant_id, idempotency_key, request_path)` was already processed.
    # WHY: Exact retry returns stored response; conflicting payload raises 409.
    # INPUT -> OUTPUT: keys + hash -> existing IdempotencyRecord or None.
    existing = await session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.tenant_id == tenant_id,
            IdempotencyRecord.idempotency_key == idempotency_key,
            IdempotencyRecord.request_path == request_path,
        )
    )
    if existing is None:
        return None
    if existing.request_hash != request_hash:
        raise IdempotencyConflictError(
            f"Idempotency-Key '{idempotency_key}' was already used on '{request_path}' with a different payload."
        )
    return existing


async def save_idempotency_record(
    session: AsyncSession,
    tenant_id: str,
    idempotency_key: str,
    request_path: str,
    request_hash: str,
    response_status: int,
    response_body: dict[str, Any],
) -> IdempotencyRecord:
    # WHAT: Stores the outcome of a mutating POST in the same transaction as the domain write.
    # WHY: Guarantees future retries mirror the exact original status & JSON body.
    rec = IdempotencyRecord(
        tenant_id=tenant_id,
        idempotency_key=idempotency_key,
        request_path=request_path,
        request_hash=request_hash,
        response_status=response_status,
        response_body_json=response_body,
    )
    session.add(rec)
    return rec
