# ==========================================================
# FILE: tests/integration/test_phase2_ingestion_and_cost.py
# PURPOSE: Full Phase 2 integration tests (auth, RBAC, idempotency, concurrency, PII, budgets, SSRF)
# PART OF FLOW: Step 2 of 6 (Phase 2 gate verification)
# CALLED BY: pytest
# CALLS: FastAPI app via httpx.AsyncClient + isolated SQLite DB per test
# ==========================================================

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from scripts.seed import seed_database
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentproof.api.main import create_app
from agentproof.config import get_settings
from agentproof.cost.budget import current_month_key
from agentproof.cost.pricing import PricingCalculator
from agentproof.db.models import AlertEvent, CostLedger, EvalRun, OutboxEvent, Tenant, Trace
from agentproof.db.session import get_db_session
from agentproof.logging import JsonLogFormatter, scrub_pii_and_secrets
from agentproof.security.ratelimit import TenantRateLimiter
from agentproof.security.ssrf import SSRFBlockedError, validate_outbound_url


# ---- SECTION: Test Fixture (Isolated Migrated + Seeded Async DB) ----
@pytest.fixture
async def client_and_db(tmp_path: Path):
    db_file = tmp_path / "phase2.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", sync_url)
    command.upgrade(cfg, "head")
    seed_database(sync_url)

    engine = create_async_engine(async_url, future=True)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    app = create_app(rate_limiter=TenantRateLimiter(requests_per_minute=5000))

    async def _override_db():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_db_session] = _override_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, session_factory, app

    await engine.dispose()


def _headers(role: str = "operator", extra: dict[str, str] | None = None) -> dict[str, str]:
    settings = get_settings()
    key_map = {
        "admin": settings.seed_admin_api_key,
        "operator": settings.seed_operator_api_key,
        "viewer": settings.seed_viewer_api_key,
        "shoppulse": f"{settings.seed_operator_api_key}_shoppulse",
    }
    h = {"X-API-Key": key_map[role]}
    if extra:
        h.update(extra)
    return h


def _sample_trace(trace_id: str = "tr-001", output_text: str = "Order #101 shipped!") -> dict:
    return {
        "trace_id": trace_id,
        "agent_name": "support-bot-en-te",
        "language": "en-te",
        "status": "ok",
        "input_text": "Naa order #101 ekkada? Email test@example.in phone +91 9876543210",
        "output_text": output_text,
        "spans": [
            {
                "span_id": "sp-1",
                "name": "llm_reply",
                "span_type": "llm",
                "provider": "gemini",
                "model": "gemini/gemini-2.5-flash",
                # Hand-calc check:
                #   fresh input:  1_000 * 300_000 / 1e6 = 300
                #   cached input: 2_000 *  75_000 / 1e6 = 150
                #   output+reas:  (100 + 400) * 2_500_000 / 1e6 = 1_250
                #   total = 1_700 micro-dollars exact!
                "input_tokens": 1000,
                "cached_input_tokens": 2000,
                "output_tokens": 100,
                "reasoning_tokens": 400,
                "latency_ms": 210,
                "attributes": {"aadhaar": "2345 6789 0123", "pan": "ABCDE1234F"},
            }
        ],
    }


# ---- SECTION: System, Auth, RBAC & Validation Tests ----
@pytest.mark.integration
async def test_health_ready_metrics_endpoints(client_and_db) -> None:
    client, _, _ = client_and_db
    r_health = await client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"

    r_ready = await client.get("/ready")
    assert r_ready.status_code == 200
    assert r_ready.json()["checks"]["database"] == "ok"

    r_metrics = await client.get("/metrics")
    assert r_metrics.status_code == 200
    assert "agentproof_http_requests_total" in r_metrics.text


@pytest.mark.integration
async def test_auth_and_rbac_enforcement(client_and_db) -> None:
    client, _, _ = client_and_db

    # Missing key -> 401
    assert (await client.post("/traces", json=_sample_trace())).status_code == 401
    # Invalid key -> 401
    assert (
        await client.post("/traces", json=_sample_trace(), headers={"X-API-Key": "wrong"})
    ).status_code == 401
    # Viewer cannot ingest traces -> 403
    assert (
        await client.post("/traces", json=_sample_trace(), headers=_headers("viewer"))
    ).status_code == 403
    # Operator cannot mutate monthly budget -> 403
    mkey = current_month_key()
    assert (
        await client.put(
            f"/budgets/{mkey}",
            json={"limit_microusd": 100000},
            headers=_headers("operator"),
        )
    ).status_code == 403
    # Bad payload gives clean 422 (never 500)
    bad = _sample_trace()
    bad["spans"][0]["input_tokens"] = -5
    assert (
        await client.post("/traces", json=bad, headers=_headers("operator"))
    ).status_code == 422


@pytest.mark.integration
async def test_input_size_limit_and_rate_limiter(client_and_db) -> None:
    client, _, app = client_and_db
    # Oversized Content-Length -> 413
    r_big = await client.post(
        "/traces",
        content=b"{}",
        headers=_headers("operator", {"Content-Length": "99999999", "Content-Type": "application/json"}),
    )
    assert r_big.status_code == 413

    # Tight per-tenant rate limiter -> 429 with Retry-After header
    app.state.rate_limiter = TenantRateLimiter(requests_per_minute=2)
    h = _headers("viewer")
    assert (await client.get("/traces", headers=h)).status_code == 200
    assert (await client.get("/traces", headers=h)).status_code == 200
    r_limited = await client.get("/traces", headers=h)
    assert r_limited.status_code == 429
    assert "retry-after" in {k.lower() for k in r_limited.headers}


# ---- SECTION: Idempotent Tracing, Pricing, Tenant Isolation & PII Scrubbing ----
@pytest.mark.integration
async def test_idempotent_trace_mirror_conflict_and_exact_pricing(client_and_db) -> None:
    client, session_factory, _ = client_and_db
    payload = _sample_trace("tr-idem-1")

    # First submit -> 201 Created, exact hand-calculated 1,700 micro-dollars
    r1 = await client.post("/traces", json=payload, headers=_headers("operator"))
    assert r1.status_code == 201
    b1 = r1.json()
    assert b1["total_cost_microusd"] == 1700
    assert b1["spans"][0]["cost_microusd"] == 1700

    # [SECURITY] PII redacted in stored trace & attributes
    assert "9876543210" not in b1["input_redacted"]
    assert "test@example.in" not in b1["input_redacted"]
    assert "2345 6789 0123" not in json.dumps(b1["spans"][0]["attributes"])
    assert "ABCDE1234F" not in json.dumps(b1["spans"][0]["attributes"])

    # Exact retry -> 200 mirrored response + X-Idempotency-Replayed header
    r2 = await client.post("/traces", json=payload, headers=_headers("operator"))
    assert r2.status_code == 200
    assert r2.headers.get("X-Idempotency-Replayed") == "true"
    assert r2.json() == b1

    # Conflicting payload under same trace_id -> 409 Conflict
    conflict = _sample_trace("tr-idem-1", output_text="DIFFERENT OUTPUT")
    r3 = await client.post("/traces", json=conflict, headers=_headers("operator"))
    assert r3.status_code == 409

    # Verify DB has EXACTLY 1 trace row & 1 cost ledger row & 1 outbox event
    async with session_factory() as s:
        assert await s.scalar(select(func.count(Trace.id))) == 1
        assert await s.scalar(select(func.count(CostLedger.id))) == 1
        assert await s.scalar(select(func.count(OutboxEvent.id))) == 1

    # [SECURITY] Tenant isolation: ShopPulse cannot read Acme's trace
    r_other = await client.get("/traces/tr-idem-1", headers=_headers("shoppulse"))
    assert r_other.status_code == 404
    # Same tenant viewer CAN read it
    r_ok = await client.get("/traces/tr-idem-1", headers=_headers("viewer"))
    assert r_ok.status_code == 200


@pytest.mark.integration
async def test_idempotency_key_header_replay_and_conflict(client_and_db) -> None:
    client, _, _ = client_and_db
    p1 = _sample_trace("tr-hdr-1")
    h = _headers("operator", {"Idempotency-Key": "req-abc-1"})

    r1 = await client.post("/traces", json=p1, headers=h)
    assert r1.status_code == 201
    r2 = await client.post("/traces", json=p1, headers=h)
    assert r2.status_code == 200
    assert r2.headers.get("X-Idempotency-Replayed") == "true"
    assert r2.json() == r1.json()

    p2 = _sample_trace("tr-hdr-2")
    r3 = await client.post("/traces", json=p2, headers=h)
    assert r3.status_code == 409


@pytest.mark.integration
async def test_concurrent_double_submit_stores_exactly_one_row(client_and_db) -> None:
    # [TEST] Fire 5 identical POST /traces simultaneously -> 1 DB row, 1 ledger row!
    client, session_factory, _ = client_and_db
    payload = _sample_trace("tr-race-1")
    h = _headers("operator")

    responses = await asyncio.gather(
        *[client.post("/traces", json=payload, headers=h) for _ in range(5)]
    )
    statuses = sorted(r.status_code for r in responses)
    assert statuses.count(201) == 1
    assert statuses.count(200) == 4
    bodies = [r.json() for r in responses]
    assert all(b["id"] == bodies[0]["id"] for b in bodies)

    async with session_factory() as s:
        assert await s.scalar(select(func.count(Trace.id)).where(Trace.trace_id == "tr-race-1")) == 1
        assert await s.scalar(select(func.count(CostLedger.id))) == 1


# ---- SECTION: Budget Boundary (80% Warn, Exact 100% Allow, +1 Microusd -> 402, Concurrency -> 429) ----
@pytest.mark.integration
async def test_budget_boundary_exact_rule_and_concurrency_cap(client_and_db) -> None:
    client, session_factory, _ = client_and_db
    mkey = current_month_key()

    # Step 1: Admin sets tenant monthly budget to exact 10,000 micro-dollars, max_concurrent=1
    r_set = await client.put(
        f"/budgets/{mkey}",
        json={
            "limit_microusd": 10_000,
            "soft_warn_pct": 80,
            "hard_block_pct": 100,
            "max_concurrent_runs": 1,
        },
        headers=_headers("admin"),
    )
    assert r_set.status_code == 200
    assert r_set.json()["limit_microusd"] == 10_000

    # Step 2: Check 8,000 (exact 80%) -> ALLOWED with soft_warn_triggered=True
    r_warn = await client.post(
        f"/budgets/{mkey}/check",
        json={"estimated_microusd": 8_000},
        headers=_headers("operator"),
    )
    assert r_warn.status_code == 200
    assert r_warn.json()["soft_warn_triggered"] is True

    # Step 3: Check 10,000 (exact 100.000%) -> ALLOWED per documented `<= limit` rule!
    r_exact = await client.post(
        f"/budgets/{mkey}/check",
        json={"estimated_microusd": 10_000},
        headers=_headers("operator"),
    )
    assert r_exact.status_code == 200
    assert r_exact.json()["allowed"] is True

    # Step 4: Check 10,001 (1 micro-dollar over!) -> BLOCKED with HTTP 402 & $0 spent!
    r_over = await client.post(
        f"/budgets/{mkey}/check",
        json={"estimated_microusd": 10_001},
        headers=_headers("operator"),
    )
    assert r_over.status_code == 402
    assert r_over.json()["allowed"] is False

    # Verify nothing was charged to cost_ledger & soft warning was recorded
    async with session_factory() as s:
        assert await s.scalar(select(func.sum(CostLedger.amount_microusd))) in (None, 0)
        assert await s.scalar(select(func.count(AlertEvent.id))) >= 1

        # Step 5: Insert 1 active eval run -> next check returns HTTP 429
        tenant = await s.scalar(select(Tenant).where(Tenant.slug == "acme-india"))
        assert tenant is not None
        from agentproof.db.models import Agent

        agent = await s.scalar(select(Agent).where(Agent.tenant_id == tenant.id))
        assert agent is not None
        s.add(
            EvalRun(
                tenant_id=tenant.id,
                agent_id=agent.id,
                suite_name="support",
                dataset_version="v1",
                prompt_hash="abc",
                model_id="mock/agentproof-mock-v1",
                provider="mock",
                status="running",
            )
        )
        await s.commit()

    r_conc = await client.post(
        f"/budgets/{mkey}/check",
        json={"estimated_microusd": 100},
        headers=_headers("operator"),
    )
    assert r_conc.status_code == 429


# ---- SECTION: Log Scrubbing, Pricing Edge Cases & SSRF Guard ----
@pytest.mark.unit
def test_json_logger_never_leaks_pii_or_secrets() -> None:
    fmt = JsonLogFormatter()
    fake_groq_key = "gsk_" + "1234567890abcdefghijklmnop"
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=f"Key {fake_groq_key} Aadhaar 2345 6789 0123 PAN ABCDE1234F phone +91 9876543210 email a@b.in",
        args=(),
        exc_info=None,
    )
    out = fmt.format(rec)
    parsed = json.loads(out)
    for leaked in (fake_groq_key, "2345 6789 0123", "ABCDE1234F", "9876543210", "a@b.in"):
        assert leaked not in parsed["msg"]

    cleaned, hits = scrub_pii_and_secrets("Bearer my_secret_token_value")
    assert "my_secret_token_value" not in cleaned
    assert "BEARER_TOKEN" in hits


@pytest.mark.unit
def test_ssrf_guard_blocks_internal_urls_and_allows_allowlist() -> None:
    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/admin",
        "https://localhost:6379/",
        "https://10.0.0.5/internal",
        "file:///etc/passwd",
        "https://user:pass@api.example.com/hook",
        "https://evil.example.com/steal",
    ):
        with pytest.raises(SSRFBlockedError):
            validate_outbound_url(bad_url, allowed_hosts={"api.example.com"})

    safe = validate_outbound_url(
        "https://api.example.com/webhook", allowed_hosts={"api.example.com"}
    )
    assert safe == "https://api.example.com/webhook"


@pytest.mark.unit
def test_pricing_rounding_and_unknown_model() -> None:
    calc = PricingCalculator()
    # 1 token at 300_000 / 1M = 0.3 micro-dollar -> ceil rounds UP to 1 micro-dollar!
    b = calc.compute_cost("gemini/gemini-2.5-flash", input_tokens=1)
    assert b.total_microusd == 1

    with pytest.raises(ValueError):
        calc.compute_cost("not-a-real-model", input_tokens=10)
    with pytest.raises(ValueError):
        calc.compute_cost("gemini/gemini-2.5-flash", input_tokens=-1)
