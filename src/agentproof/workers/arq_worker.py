# ==========================================================
# FILE: src/agentproof/workers/arq_worker.py
# PURPOSE: arq Redis worker entrypoint used by docker-compose `worker` service
# PART OF FLOW: Step 5 of 6 (async distributed job runner)
# CALLED BY: `arq agentproof.workers.arq_worker.WorkerSettings`
# CALLS: workers/tasks.py, db/session.py, config.py
# ==========================================================

from __future__ import annotations

from arq.connections import RedisSettings

from agentproof.config import get_settings
from agentproof.db.session import get_async_session_factory
from agentproof.workers.tasks import dispatch_outbox_batch, execute_eval_run_task


async def run_eval_job(
    ctx: dict,
    run_id: str,
    prompt_version: str = "v1_good",
    repeat_runs: int = 1,
) -> dict:
    # WHAT: arq wrapper around `execute_eval_run_task` using shared process DB session factory.
    factory = get_async_session_factory()
    return await execute_eval_run_task(
        session_factory=factory,
        run_id=run_id,
        prompt_version=prompt_version,
        repeat_runs=repeat_runs,
    )


async def dispatch_outbox_job(ctx: dict) -> dict:
    # WHAT: Periodic arq cron task draining pending OutboxEvents into webhooks/queues/DLQ.
    factory = get_async_session_factory()
    return await dispatch_outbox_batch(session_factory=factory)


class WorkerSettings:
    # arq reads this class to register functions, retry policy, and Redis connection.
    functions = [run_eval_job, dispatch_outbox_job]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_tries = 3
    job_timeout = 300
