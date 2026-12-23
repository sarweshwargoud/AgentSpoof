# ==========================================================
# FILE: src/agentproof/security/auth.py
# PURPOSE: API-key authentication, RBAC role enforcement & tenant RLS activation
# PART OF FLOW: Step 2 of 6 (every protected API call passes here first)
# CALLED BY: FastAPI routes via Depends(require_role(...))
# CALLS: agentproof.config, agentproof.db.models, agentproof.db.session
# ==========================================================

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.config import get_settings
from agentproof.db.models import ApiKey, Tenant
from agentproof.db.session import get_db_session, set_tenant_context
from agentproof.logging import tenant_id_var

# ---- SECTION: RBAC Role Hierarchy ----
# RBAC (Role-Based Access Control) = permissions attached to roles instead of individual users.
# Higher number includes permissions of lower numbers: admin > operator > viewer.
ROLE_LEVEL: dict[str, int] = {
    "viewer": 1,
    "operator": 2,
    "admin": 3,
}


@dataclass(frozen=True)
class AuthContext:
    # WHAT: Verified caller identity extracted from X-API-Key.
    # WHY: Passes tenant_id & role down cleanly without re-querying the DB inside services.
    # INPUT -> OUTPUT: immutable dataclass passed into route handlers.
    tenant_id: str
    tenant_slug: str
    api_key_id: str
    role: str


def hash_api_key(raw_key: str, pepper: str) -> str:
    # WHAT: Computes SHA-256 hash of `pepper:raw_key`.
    # WHY: [SECURITY] Matches scripts/seed.py so DB never holds plaintext secrets.
    # INPUT -> OUTPUT: ("ap_demo", "pepper") -> 64-char hex string.
    return hashlib.sha256(f"{pepper}:{raw_key}".encode()).hexdigest()


async def get_auth_context(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    session: AsyncSession = Depends(get_db_session),
) -> AuthContext:
    # WHAT: Validates `X-API-Key` header against active `api_keys` & `tenants`, sets RLS context.
    # WHY: [SECURITY] Rejects missing/invalid/revoked keys with 401 before touching domain logic.
    # INPUT -> OUTPUT: HTTP header X-API-Key -> AuthContext(tenant_id, slug, key_id, role).
    # Step 1: Reject requests missing the X-API-Key header.
    if not x_api_key or not x_api_key.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-API-Key header.",
        )

    # Step 2: Hash the incoming key using the configured server pepper.
    settings = get_settings()
    incoming_hash = hash_api_key(x_api_key.strip(), settings.api_key_pepper)

    # Step 3: Look up matching API key joined with its owning tenant.
    row = (
        await session.execute(
            select(ApiKey, Tenant)
            .join(Tenant, Tenant.id == ApiKey.tenant_id)
            .where(ApiKey.key_hash == incoming_hash)
        )
    ).first()

    # [SECURITY] Constant-time compare defends against subtle timing attacks on hash comparison.
    if row is None or not hmac.compare_digest(row[0].key_hash, incoming_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key.",
        )

    api_key, tenant = row
    if api_key.revoked_at is not None or not tenant.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key is revoked or tenant is inactive.",
        )

    # Step 4: Activate PostgreSQL Row-Level Security + structured-log tenant context.
    await set_tenant_context(session, tenant.id)
    tenant_id_var.set(tenant.id)

    return AuthContext(
        tenant_id=tenant.id,
        tenant_slug=tenant.slug,
        api_key_id=api_key.id,
        role=api_key.role,
    )


def require_role(min_role: str) -> Callable:
    # WHAT: FastAPI dependency factory enforcing minimum RBAC role.
    # WHY: Prevents a read-only `viewer` dashboard key from modifying budgets or ingesting traces.
    # INPUT -> OUTPUT: "operator" -> dependency returning AuthContext or raising HTTP 403.
    required_level = ROLE_LEVEL[min_role]

    async def _checker(ctx: AuthContext = Depends(get_auth_context)) -> AuthContext:
        if ROLE_LEVEL.get(ctx.role, 0) < required_level:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{ctx.role}' lacks permission; requires '{min_role}' or higher.",
            )
        return ctx

    return _checker
