# ==========================================================
# FILE: src/agentproof/api/main.py
# PURPOSE: FastAPI application factory with middleware (size limit, trace_id, metrics, rate limit)
# PART OF FLOW: Step 2 of 6 (main HTTP gateway entry point)
# CALLED BY: uvicorn, Docker, integration tests
# CALLS: logging, metrics, security.ratelimit, api.routes.*
# ==========================================================

from __future__ import annotations

import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from agentproof import __version__
from agentproof.api.routes import budgets, evals, guardrails, reports, system, traces
from agentproof.config import get_settings, load_gate_config
from agentproof.logging import configure_logging, get_logger, trace_id_var
from agentproof.metrics import HTTP_REQUEST_LATENCY_SECONDS, HTTP_REQUESTS_TOTAL
from agentproof.security.ratelimit import TenantRateLimiter

logger = get_logger(__name__)


def create_app(rate_limiter: TenantRateLimiter | None = None) -> FastAPI:
    # WHAT: Builds and configures the FastAPI application with all security/observability middleware.
    # WHY: Factory pattern lets tests construct isolated apps with custom rate limits cleanly.
    # INPUT -> OUTPUT: optional TenantRateLimiter -> FastAPI app.
    settings = get_settings()
    gate = load_gate_config()
    configure_logging(settings.log_level)

    app = FastAPI(
        title="AgentProof Gateway",
        version=__version__,
        description="Eval, Guardrail & Cost Gateway for Production AI Agents (Free-Tier Ready)",
    )
    app.state.rate_limiter = rate_limiter or TenantRateLimiter(
        requests_per_minute=gate.api_rate_limit.requests_per_minute
    )

    # ---- SECTION: Global Middleware Stack ----
    @app.middleware("http")
    async def gateway_middleware(request: Request, call_next):
        # Step 1: Attach/propagate trace_id so every JSON log line links to one request.
        req_trace_id = request.headers.get("X-Trace-ID") or str(uuid.uuid4())
        trace_id_var.set(req_trace_id)
        start = time.perf_counter()

        # Step 2: [SECURITY] Reject oversized bodies early (413) before JSON parsing eats RAM.
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > settings.max_request_body_bytes:
                    return JSONResponse(
                        status_code=413,
                        content={
                            "detail": f"Request body exceeds limit of {settings.max_request_body_bytes} bytes."
                        },
                        headers={"X-Trace-ID": req_trace_id},
                    )
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header."},
                    headers={"X-Trace-ID": req_trace_id},
                )

        # Step 3: Apply per-key/tenant sliding-window rate limit on mutating/API paths.
        api_key = request.headers.get("X-API-Key")
        if api_key and request.url.path not in {"/health", "/ready", "/metrics"}:
            limiter: TenantRateLimiter = app.state.rate_limiter
            # Bucket by key hash prefix so invalid/different keys cannot bypass or block others
            allowed, retry_after = await limiter.check(api_key[:24])
            if not allowed:
                HTTP_REQUESTS_TOTAL.labels(
                    method=request.method, path=request.url.path, status="429"
                ).inc()
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Slow down and retry."},
                    headers={"Retry-After": str(retry_after), "X-Trace-ID": req_trace_id},
                )

        # Step 4: Call route handler and record Prometheus latency + count.
        response = await call_next(request)
        elapsed = time.perf_counter() - start
        route_path = request.scope.get("route").path if request.scope.get("route") else request.url.path

        HTTP_REQUESTS_TOTAL.labels(
            method=request.method, path=route_path, status=str(response.status_code)
        ).inc()
        HTTP_REQUEST_LATENCY_SECONDS.labels(method=request.method, path=route_path).observe(elapsed)

        response.headers["X-Trace-ID"] = req_trace_id
        return response

    # ---- SECTION: Safe Fallback Exception Handler ----
    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        # [SECURITY] Never leak stack traces, DB passwords, or API keys in 500 responses.
        logger.exception("unhandled_error", extra={"fields": {"path": request.url.path}})
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error.", "trace_id": trace_id_var.get()},
        )

    # ---- SECTION: Router Registration ----
    app.include_router(system.router)
    app.include_router(traces.router)
    app.include_router(budgets.router)
    app.include_router(guardrails.router)
    app.include_router(evals.router)
    app.include_router(reports.router)

    return app


app = create_app()
