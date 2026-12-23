# ==========================================================
# FILE: src/agentproof/db/session.py
# PURPOSE: Async/sync SQLAlchemy engines, session factories & Postgres RLS helper
# PART OF FLOW: Step 1 of 6 (DB connection management for API, workers, seed)
# CALLED BY: api/main.py, workers/tasks.py, scripts/seed.py, tests
# CALLS: config.py, sqlalchemy
# ==========================================================

from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker

from agentproof.config import get_settings

# ---- SECTION: Engine & Session Factories ----
_async_engine: AsyncEngine | None = None
_async_session_factory: async_sessionmaker[AsyncSession] | None = None


def build_async_engine(database_url: str | None = None) -> AsyncEngine:
    # WHAT: Creates an async SQLAlchemy engine tuned for Postgres or SQLite.
    # WHY: FastAPI is async; blocking DB drivers stall all concurrent users during queries.
    # INPUT -> OUTPUT: DB URL -> AsyncEngine.
    # Step 1: Resolve DB URL from argument or Settings.
    url = database_url or get_settings().database_url
    # Step 2: Postgres uses connection pooling; SQLite uses NullPool-friendly defaults.
    kwargs: dict = {"echo": False, "future": True}
    if url.startswith("postgresql"):
        kwargs.update({"pool_size": 10, "max_overflow": 20, "pool_pre_ping": True})
    return create_async_engine(url, **kwargs)


def build_sync_engine(database_sync_url: str | None = None):
    # WHAT: Creates a sync SQLAlchemy engine for Alembic migrations and CLI seed scripts.
    # WHY: Alembic and short one-off scripts are simpler and safer with sync transactions.
    # INPUT -> OUTPUT: sync DB URL -> Engine.
    url = database_sync_url or get_settings().database_sync_url
    kwargs: dict = {"echo": False, "future": True}
    if url.startswith("postgresql"):
        kwargs.update({"pool_pre_ping": True})
    return create_engine(url, **kwargs)


def get_async_session_factory() -> async_sessionmaker[AsyncSession]:
    # WHAT: Lazily initializes the process-wide async session factory.
    # WHY: Tests can override env vars before the first DB call without import-time crashes.
    # INPUT -> OUTPUT: () -> async_sessionmaker[AsyncSession].
    global _async_engine, _async_session_factory
    if _async_session_factory is None:
        _async_engine = build_async_engine()
        _async_session_factory = async_sessionmaker(
            _async_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _async_session_factory


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    # WHAT: FastAPI dependency yielding one DB session per HTTP request.
    # WHY: Ensures sessions always close cleanly even if an endpoint raises an exception.
    # INPUT -> OUTPUT: async generator yielding AsyncSession.
    factory = get_async_session_factory()
    async with factory() as session:
        yield session


def reset_engine_cache() -> None:
    # WHAT: Clears cached engine/factory singletons.
    # WHY: [TEST] Lets integration tests swap databases cleanly between runs.
    # INPUT -> OUTPUT: () -> None.
    global _async_engine, _async_session_factory
    _async_engine = None
    _async_session_factory = None


# ---- SECTION: PostgreSQL Row-Level Security (RLS) Context ----
# Row-Level Security (RLS) = database-enforced lock checking every query row's tenant_id.
# Even if a developer forgets `WHERE tenant_id = ...`, Postgres refuses to leak another tenant's rows!
async def set_tenant_context(session: AsyncSession, tenant_id: str) -> None:
    # WHAT: Sets `app.current_tenant_id` for the current PostgreSQL transaction.
    # WHY: [SECURITY] Activates RLS policies automatically across all tenant-scoped tables.
    # INPUT -> OUTPUT: (AsyncSession, "tenant-uuid") -> None (no-op on SQLite).
    # Step 1: Check DB dialect; SQLite lacks RLS so app-layer filters handle isolation there.
    bind = session.get_bind()
    if bind.dialect.name == "postgresql":
        # `is_local = true` scopes this setting to the current transaction only (pool-safe!).
        await session.execute(
            text("SELECT set_config('app.current_tenant_id', :tid, true)"),
            {"tid": tenant_id},
        )


def set_tenant_context_sync(session: Session, tenant_id: str) -> None:
    # WHAT: Sync companion of `set_tenant_context` for scripts/migrations.
    # WHY: [SECURITY] Keeps RLS active in seed scripts and sync jobs too.
    # INPUT -> OUTPUT: (Session, "tenant-uuid") -> None.
    bind = session.get_bind()
    if bind.dialect.name == "postgresql":
        session.execute(
            text("SELECT set_config('app.current_tenant_id', :tid, true)"),
            {"tid": tenant_id},
        )


def make_sync_session_factory(database_sync_url: str | None = None) -> sessionmaker[Session]:
    # WHAT: Helper returning a sync sessionmaker bound to a fresh sync engine.
    # WHY: Used cleanly by `scripts/seed.py` without global state.
    # INPUT -> OUTPUT: optional sync URL -> sessionmaker[Session].
    engine = build_sync_engine(database_sync_url)
    return sessionmaker(bind=engine, expire_on_commit=False)
