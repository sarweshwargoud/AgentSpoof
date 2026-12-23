# ==========================================================
# FILE: scripts/seed.py
# PURPOSE: Idempotent database seed for demo tenants, API keys, agents & budgets
# PART OF FLOW: Step 1 of 6 (one-command developer/reviewer setup)
# CALLED BY: CLI (`python scripts/seed.py`), Docker API startup, Phase 1 tests
# CALLS: agentproof.config, agentproof.db.models, agentproof.db.session
# ==========================================================

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.config import get_settings, load_gate_config
from agentproof.db.models import Agent, ApiKey, Budget, Tenant
from agentproof.db.session import make_sync_session_factory


def hash_api_key(raw_key: str, pepper: str) -> str:
    # WHAT: Hashes a raw API key with a server-side pepper using SHA-256.
    # WHY: [SECURITY] Storing plaintext API keys in DB is dangerous; if DB leaks,
    #      attackers still cannot recover keys without the secret pepper.
    # INPUT -> OUTPUT: ("ap_demo", "pepper") -> 64-char hex digest.
    return hashlib.sha256(f"{pepper}:{raw_key}".encode()).hexdigest()


def current_month_key() -> str:
    # WHAT: Returns current UTC month key as "YYYY-MM".
    # WHY: Budgets reset monthly; UTC avoids IST/PST mismatch across servers.
    # INPUT -> OUTPUT: () -> "2026-12".
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _upsert_tenant(session: Session, slug: str, name: str) -> Tenant:
    # WHAT: Gets an existing tenant by slug or creates a new one.
    # WHY: [EDGE] Makes seeding idempotent—running twice creates 0 duplicates.
    # INPUT -> OUTPUT: (session, "acme-india", "Acme India") -> Tenant row.
    tenant = session.scalar(select(Tenant).where(Tenant.slug == slug))
    if tenant is None:
        tenant = Tenant(slug=slug, name=name, is_active=True)
        session.add(tenant)
        session.flush()
    return tenant


def _upsert_api_key(
    session: Session,
    tenant_id: str,
    name: str,
    raw_key: str,
    role: str,
    pepper: str,
) -> ApiKey:
    # WHAT: Inserts an API key record if its SHA-256 hash does not exist yet.
    # WHY: Safe across repeated boots in Docker Compose.
    # INPUT -> OUTPUT: (session, tid, "admin", raw_key, "admin", pepper) -> ApiKey.
    key_hash = hash_api_key(raw_key, pepper)
    existing = session.scalar(select(ApiKey).where(ApiKey.key_hash == key_hash))
    if existing is None:
        existing = ApiKey(
            tenant_id=tenant_id,
            name=name,
            key_prefix=raw_key[:12],
            key_hash=key_hash,
            role=role,
        )
        session.add(existing)
        session.flush()
    return existing


def _upsert_agent(session: Session, tenant_id: str, name: str, description: str, model: str) -> Agent:
    # WHAT: Registers an agent under a tenant if not already present.
    # WHY: Keeps seed idempotent so CI/Docker restarts never duplicate agents.
    # INPUT -> OUTPUT: (session, tid, name, desc, model) -> Agent.
    agent = session.scalar(
        select(Agent).where(Agent.tenant_id == tenant_id, Agent.name == name)
    )
    if agent is None:
        agent = Agent(
            tenant_id=tenant_id,
            name=name,
            description=description,
            default_model=model,
        )
        session.add(agent)
        session.flush()
    return agent


def _upsert_budget(
    session: Session,
    tenant_id: str,
    month_key: str,
    limit_microusd: int,
    soft_warn_pct: int,
    hard_block_pct: int,
    max_concurrent_runs: int,
) -> Budget:
    # WHAT: Ensures a tenant has a monthly micro-dollar budget row.
    # WHY: [MONEY] Every eval run checks this row before spending a single token.
    # INPUT -> OUTPUT: tenant + limits -> Budget.
    budget = session.scalar(
        select(Budget).where(Budget.tenant_id == tenant_id, Budget.month_key == month_key)
    )
    if budget is None:
        budget = Budget(
            tenant_id=tenant_id,
            month_key=month_key,
            limit_microusd=limit_microusd,
            soft_warn_pct=soft_warn_pct,
            hard_block_pct=hard_block_pct,
            max_concurrent_runs=max_concurrent_runs,
        )
        session.add(budget)
        session.flush()
    return budget


def seed_database(database_sync_url: str | None = None) -> dict[str, int]:
    # WHAT: Seeds two isolated demo tenants, RBAC keys, agents, and monthly budgets.
    # WHY: Two tenants let reviewers verify tenant isolation (Tenant B cannot see Tenant A).
    # INPUT -> OUTPUT: optional DB URL -> summary dict of seeded entity counts.
    settings = get_settings()
    gate = load_gate_config()
    month_key = current_month_key()
    SessionLocal = make_sync_session_factory(database_sync_url)

    with SessionLocal() as session:
        # Step 1: Seed primary tenant (Acme India Support) with admin, operator & viewer keys
        acme = _upsert_tenant(session, "acme-india", "Acme India E-Commerce")
        _upsert_api_key(
            session, acme.id, "acme-admin", settings.seed_admin_api_key, "admin", settings.api_key_pepper
        )
        _upsert_api_key(
            session, acme.id, "acme-operator", settings.seed_operator_api_key, "operator", settings.api_key_pepper
        )
        _upsert_api_key(
            session, acme.id, "acme-viewer", settings.seed_viewer_api_key, "viewer", settings.api_key_pepper
        )
        _upsert_agent(
            session,
            acme.id,
            "support-bot-en-te",
            "Customer support agent answering English + Telugu/Hinglish with order/refund/FAQ tools",
            "groq/llama-3.3-70b-versatile",
        )
        _upsert_budget(
            session,
            acme.id,
            month_key,
            gate.budget.default_monthly_limit_microusd,
            gate.budget.soft_warn_pct,
            gate.budget.hard_block_pct,
            gate.budget.max_concurrent_eval_runs,
        )

        # Step 2: Seed second tenant (ShopPulse Hyderabad) to test tenant isolation
        shop = _upsert_tenant(session, "shoppulse-hyd", "ShopPulse Hyderabad")
        _upsert_api_key(
            session,
            shop.id,
            "shoppulse-operator",
            f"{settings.seed_operator_api_key}_shoppulse",
            "operator",
            settings.api_key_pepper,
        )
        _upsert_agent(
            session,
            shop.id,
            "shoppulse-assistant",
            "Isolated second-tenant support agent",
            "gemini/gemini-2.5-flash-lite",
        )
        _upsert_budget(
            session,
            shop.id,
            month_key,
            gate.budget.default_monthly_limit_microusd,
            gate.budget.soft_warn_pct,
            gate.budget.hard_block_pct,
            gate.budget.max_concurrent_eval_runs,
        )

        session.commit()

        return {
            "tenants": session.query(Tenant).count(),
            "api_keys": session.query(ApiKey).count(),
            "agents": session.query(Agent).count(),
            "budgets": session.query(Budget).count(),
        }


if __name__ == "__main__":
    counts = seed_database()
    print(f"Seed complete (idempotent): {counts}")
