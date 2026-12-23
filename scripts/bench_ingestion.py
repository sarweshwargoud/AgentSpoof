# ==========================================================
# FILE: scripts/bench_ingestion.py
# PURPOSE: Reproducible ingestion throughput & zero-duplicate proof benchmark
# PART OF FLOW: Step 6 of 6 (measures req/s + verifies DB row exactness)
# ==========================================================

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentproof.api.main import create_app
from agentproof.config import PROJECT_ROOT, get_settings
from agentproof.db.models import CostLedger, Trace
from agentproof.db.session import get_db_session
from agentproof.security.ratelimit import TenantRateLimiter

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from scripts.seed import seed_database


async def run_benchmark(unique_count: int = 200, retry_count: int = 100) -> dict:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "bench.db"
        sync_url = f"sqlite:///{db_file.as_posix()}"
        async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
        cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
        cfg.set_main_option("sqlalchemy.url", sync_url)
        command.upgrade(cfg, "head")
        seed_database(sync_url)

        engine = create_async_engine(async_url, future=True)
        sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        app = create_app(rate_limiter=TenantRateLimiter(requests_per_minute=100_000))

        async def _override():
            async with sf() as s:
                yield s

        app.dependency_overrides[get_db_session] = _override
        headers = {"X-API-Key": get_settings().seed_operator_api_key}

        def _body(tid: str) -> dict:
            return {
                "trace_id": tid,
                "agent_name": "support-bot-en-te",
                "language": "en",
                "status": "ok",
                "input_text": "Where is ORD-101?",
                "output_text": "Order ORD-101 is shipped.",
                "spans": [
                    {
                        "span_id": "sp-1",
                        "name": "llm_reply",
                        "span_type": "llm",
                        "provider": "mock",
                        "model": "mock/agentproof-mock-v1",
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "latency_ms": 10,
                    }
                ],
            }

        t0 = time.perf_counter()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://bench") as client:
            # Wave 1: 200 unique traces concurrently
            r_unique = await asyncio.gather(
                *[client.post("/traces", json=_body(f"b-{i}"), headers=headers) for i in range(unique_count)]
            )
            # Wave 2: 100 duplicate retries concurrently
            r_retry = await asyncio.gather(
                *[client.post("/traces", json=_body(f"b-{i}"), headers=headers) for i in range(retry_count)]
            )
        elapsed = max(0.001, time.perf_counter() - t0)
        total_reqs = unique_count + retry_count
        rps = round(total_reqs / elapsed, 2)

        async with sf() as s:
            trace_rows = int((await s.scalar(select(func.count(Trace.id)))) or 0)
            ledger_rows = int((await s.scalar(select(func.count(CostLedger.id)))) or 0)

        await engine.dispose()
        return {
            "total_requests": total_reqs,
            "unique_sent": unique_count,
            "retries_sent": retry_count,
            "status_201": sum(1 for r in r_unique + r_retry if r.status_code == 201),
            "status_200_replayed": sum(1 for r in r_unique + r_retry if r.status_code == 200),
            "db_trace_rows": trace_rows,
            "db_ledger_rows": ledger_rows,
            "duplicates_in_db": trace_rows - unique_count,
            "elapsed_sec": round(elapsed, 3),
            "req_per_sec": rps,
        }


if __name__ == "__main__":
    print(asyncio.run(run_benchmark()))
