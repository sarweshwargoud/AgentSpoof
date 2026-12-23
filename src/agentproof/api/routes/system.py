# ==========================================================
# FILE: src/agentproof/api/routes/system.py
# PURPOSE: Health, readiness (DB + optional Redis), and Prometheus /metrics endpoints
# PART OF FLOW: Step 2 of 6 (observability & orchestrator probes)
# CALLED BY: Docker healthcheck, Kubernetes, Prometheus, load balancer
# CALLS: db.session, metrics.render_metrics, config.get_settings
# ==========================================================

from __future__ import annotations

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text

from agentproof import __version__
from agentproof.config import get_settings
from agentproof.db.session import get_async_session_factory
from agentproof.metrics import render_metrics

router = APIRouter(tags=["system"])


@router.get("/health")
async def health() -> dict[str, str]:
    # WHAT: Liveness probe confirming the FastAPI process is running.
    # WHY: Docker/Kubernetes restarts containers only if /health fails.
    # INPUT -> OUTPUT: GET /health -> {"status": "ok", "version": "0.1.0"}.
    return {"status": "ok", "version": __version__, "mode": get_settings().agentproof_mode}


@router.get("/ready")
async def ready() -> Response:
    # WHAT: Readiness probe verifying Postgres/SQLite (and Redis when enabled) respond.
    # WHY: Load balancers stop routing traffic before a DB outage causes user-facing 500s.
    # INPUT -> OUTPUT: GET /ready -> 200 {"status": "ready", ...} or 503 degraded.
    checks: dict[str, str] = {}
    is_ready = True

    # Step 1: Verify database connectivity with a cheap SELECT 1.
    try:
        factory = get_async_session_factory()
        async with factory() as session:
            await session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = f"error: {type(exc).__name__}"
        is_ready = False

    # Step 2: Check Redis only when Redis caching/worker mode is explicitly selected.
    settings = get_settings()
    if settings.cache_backend == "redis":
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(settings.redis_url, socket_connect_timeout=1.5)
            try:
                await client.ping()
                checks["redis"] = "ok"
            finally:
                await client.aclose()
        except Exception as exc:
            checks["redis"] = f"error: {type(exc).__name__}"
            is_ready = False
    else:
        checks["redis"] = "skipped"

    status_code = 200 if is_ready else 503
    return JSONResponse(
        status_code=status_code,
        content={"status": "ready" if is_ready else "not_ready", "checks": checks},
    )


@router.get("/metrics")
async def metrics() -> Response:
    # WHAT: Exposes Prometheus counters & latency histograms in text format.
    # WHY: Standard scrape endpoint for Grafana dashboards and alerting rules.
    # INPUT -> OUTPUT: GET /metrics -> 200 text/plain Prometheus payload.
    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)
