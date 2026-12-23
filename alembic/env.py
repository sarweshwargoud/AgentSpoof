# ==========================================================
# FILE: alembic/env.py   PURPOSE: Alembic runtime runner wired to AgentProof config
# PART OF FLOW: Step 1 of 6 (runs migrations against Postgres or SQLite)
# CALLED BY: `alembic upgrade head` / `alembic downgrade base`
# CALLS: agentproof.config, agentproof.db.models.Base
# ==========================================================

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from agentproof.config import get_settings
from agentproof.db.models import Base

# ---- SECTION: Alembic Config ----
config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# [FLOW] Pull DB URL from Settings (.env / env var) unless caller passed an explicit override.
if not config.get_main_option("sqlalchemy.url") or config.get_main_option("sqlalchemy.url") == "sqlite:///./agentproof_dev.db":
    settings = get_settings()
    config.set_main_option("sqlalchemy.url", settings.database_sync_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    # WHAT: Emits raw SQL migration script without opening a live DB connection.
    # WHY: Handy for DBAs/reviewers inspecting schema changes in CI before deploy.
    # INPUT -> OUTPUT: config URL -> SQL stdout.
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # WHAT: Runs migrations inside a live transaction on Postgres or SQLite.
    # WHY: `render_as_batch=True` lets SQLite safely alter tables during downgrade/upgrade tests.
    # INPUT -> OUTPUT: live DB engine -> schema updated to target revision.
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
