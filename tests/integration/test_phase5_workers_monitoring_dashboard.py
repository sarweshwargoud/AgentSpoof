# ==========================================================
# FILE: tests/integration/test_phase5_workers_monitoring_dashboard.py
# PURPOSE: Phase 5 tests for async eval worker (202), budget 402 block, outbox DLQ,
#          drift & attack-spike alerts, human review queue & dashboard summary isolation
# PART OF FLOW: Step 5 of 6 (Phase 5 gate verification)
# CALLED BY: pytest
# ==========================================================

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from scripts.seed import seed_database
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentproof.api.main import create_app
from agentproof.config import PROJECT_ROOT, get_settings
from agentproof.cost.budget import current_month_key
from agentproof.db.models import (
    AlertEvent,
    CostLedger,
    EvalResult,
    EvalRun,
    GuardrailEvent,
    JudgeReview,
    OutboxEvent,
    Tenant,
)
from agentproof.db.session import get_db_session
from agentproof.security.ratelimit import TenantRateLimiter
from agentproof.services.monitoring import (
    detect_attack_spike_and_alert,
    detect_drift_and_alert,
    send_alert,
    should_sample_trace,
)
from agentproof.services.outbox import enqueue_outbox_event
from agentproof.workers.tasks import dispatch_outbox_batch, online_judge_and_drift_check


@pytest.fixture
async def phase5_env(tmp_path: Path):
    db_file = tmp_path / "phase5.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", sync_url)
    command.upgrade(cfg, "head")
    seed_database(sync_url)

    engine = create_async_engine(async_url, future=True)
    sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    app = create_app(rate_limiter=TenantRateLimiter(requests_per_minute=5000))
    app.state.session_factory = sf

    async def _override():
        async with sf() as s:
            yield s

    app.dependency_overrides[get_db_session] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, sf

    await engine.dispose()


def _hdr(role: str = "operator", extra: dict[str, str] | None = None) -> dict[str, str]:
    s = get_settings()
    keys = {
        "admin": s.seed_admin_api_key,
        "operator": s.seed_operator_api_key,
        "viewer": s.seed_viewer_api_key,
        "shoppulse": f"{s.seed_operator_api_key}_shoppulse",
    }
    h = {"X-API-Key": keys[role]}
    if extra:
        h.update(extra)
    return h


@pytest.mark.integration
async def test_async_eval_202_worker_report_and_dashboard_isolation(phase5_env) -> None:
    client, sf = phase5_env

    # POST /evals returns 202 Accepted and executes BackgroundTask cleanly
    payload = {
        "suite_name": "support",
        "prompt_version": "v1_good",
        "model_id": "mock/agentproof-mock-v1",
        "seed": 42,
        "estimated_microusd": 2000,
        "max_cases": 10,
    }
    r1 = await client.post("/evals", json=payload, headers=_hdr("operator", {"Idempotency-Key": "eval-k1"}))
    assert r1.status_code == 202
    run_id = r1.json()["run_id"]

    # Idempotent retry mirrors 200 without launching duplicate eval
    r_dup = await client.post("/evals", json=payload, headers=_hdr("operator", {"Idempotency-Key": "eval-k1"}))
    assert r_dup.status_code == 200
    assert r_dup.headers.get("X-Idempotency-Replayed") == "true"
    assert r_dup.json()["run_id"] == run_id

    # Background task completed -> verify EvalRun, EvalResult, CostLedger & Reports API
    r_status = await client.get(f"/evals/{run_id}", headers=_hdr("viewer"))
    assert r_status.status_code == 200
    assert r_status.json()["status"] == "completed"
    assert r_status.json()["metrics"]["pass_rate"] >= 0.8

    r_list = await client.get("/evals", headers=_hdr("viewer"))
    assert r_list.status_code == 200 and r_list.json()["count"] == 1

    r_rep_json = await client.get(f"/reports/{run_id}?format=json", headers=_hdr("viewer"))
    assert r_rep_json.status_code == 200
    assert r_rep_json.json()["total_results"] == 10

    r_rep_md = await client.get(f"/reports/{run_id}?format=markdown", headers=_hdr("viewer"))
    assert r_rep_md.status_code == 200
    assert "AgentProof Eval Report" in r_rep_md.text

    # Dashboard summary shows Acme's run; ShopPulse sees ZERO rows (tenant isolation!)
    r_dash_acme = await client.get("/reports/dashboard/summary", headers=_hdr("viewer"))
    assert r_dash_acme.status_code == 200
    assert len(r_dash_acme.json()["runs"]) == 1

    r_dash_shop = await client.get("/reports/dashboard/summary", headers=_hdr("shoppulse"))
    assert r_dash_shop.status_code == 200
    assert len(r_dash_shop.json()["runs"]) == 0

    async with sf() as s:
        assert await s.scalar(select(func.count(EvalResult.id))) == 10
        assert await s.scalar(select(func.count(CostLedger.id))) == 1


@pytest.mark.integration
async def test_over_budget_eval_returns_402_and_spends_nothing(phase5_env) -> None:
    client, sf = phase5_env
    mkey = current_month_key()
    await client.put(f"/budgets/{mkey}", json={"limit_microusd": 500}, headers=_hdr("admin"))

    r_blk = await client.post(
        "/evals",
        json={"estimated_microusd": 501, "max_cases": 5},
        headers=_hdr("operator"),
    )
    assert r_blk.status_code == 402
    assert "Nothing was spent" in r_blk.json()["detail"]

    async with sf() as s:
        assert await s.scalar(select(func.count(EvalRun.id))) == 0
        assert await s.scalar(select(func.count(CostLedger.id))) == 0


@pytest.mark.integration
async def test_outbox_retry_and_dlq_promotion_with_alert(phase5_env) -> None:
    _, sf = phase5_env
    async with sf() as s:
        tenant = await s.scalar(select(Tenant).where(Tenant.slug == "acme-india"))
        assert tenant is not None
        await enqueue_outbox_event(s, tenant.id, "eval.completed", "run-1", {"ok": True})
        await enqueue_outbox_event(s, tenant.id, "bad.event", "bad-1", {"fail": True})
        await s.commit()

    async def _flaky_dispatcher(evt: OutboxEvent) -> None:
        if evt.event_type == "bad.event":
            raise RuntimeError("webhook timeout")

    # Attempt 1: eval.completed publishes, bad.event retries
    res1 = await dispatch_outbox_batch(sf, dispatcher=_flaky_dispatcher, max_attempts=2)
    assert res1 == {"published": 1, "retried": 1, "dlq": 0}

    # Backdate next_retry_at to simulate backoff elapsed -> Attempt 2 moves bad.event to DLQ!
    async with sf() as s:
        bad_evt = await s.scalar(select(OutboxEvent).where(OutboxEvent.event_type == "bad.event"))
        assert bad_evt is not None
        from datetime import timedelta

        from agentproof.db.models import utcnow

        bad_evt.next_retry_at = utcnow() - timedelta(seconds=1)
        await s.commit()

    res2 = await dispatch_outbox_batch(sf, dispatcher=_flaky_dispatcher, max_attempts=2)
    assert res2 == {"published": 0, "retried": 0, "dlq": 1}

    async with sf() as s:
        alerts = (await s.scalars(select(AlertEvent).where(AlertEvent.alert_type == "outbox_dlq"))).all()
        assert len(alerts) == 1


@pytest.mark.integration
async def test_monitoring_sampling_drift_attack_spike_and_reviews(phase5_env) -> None:
    client, sf = phase5_env
    # Deterministic sampling
    assert should_sample_trace("tr-a", 0.0) is False
    assert should_sample_trace("tr-a", 1.0) is True
    assert should_sample_trace("tr-a", 0.5) == should_sample_trace("tr-a", 0.5)

    async with sf() as s:
        tenant = await s.scalar(select(Tenant).where(Tenant.slug == "acme-india"))
        assert tenant is not None

        # Drift alert fires when rolling mean drops >= 0.10 below baseline
        assert await detect_drift_and_alert(s, tenant.id, [0.5, 0.4, 0.45, 0.5, 0.4], baseline_mean=0.90) is True
        # No drift when scores match baseline
        assert await detect_drift_and_alert(s, tenant.id, [0.9, 0.92, 0.88, 0.91, 0.9], baseline_mean=0.90) is False

        # Attack spike alert fires on >= 5 blocked events in window
        for i in range(5):
            s.add(
                GuardrailEvent(
                    tenant_id=tenant.id,
                    layer="rules",
                    target="input",
                    action="block",
                    rule="prompt_injection_override",
                    evidence_redacted=f"sample-{i}",
                    attack_category="direct_injection",
                )
            )
        await s.commit()
        assert await detect_attack_spike_and_alert(s, tenant.id, spike_threshold=5, window_seconds=300) is True

        # Webhook alert test with mocked transport (valid HTTPS)
        await send_alert(
            s,
            tenant.id,
            "test_alert",
            "info",
            "hello",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
        )

        # Seed a pending JudgeReview and resolve via API
        run = EvalRun(
            tenant_id=tenant.id,
            agent_id=(await s.scalar(select(Tenant.id))) or tenant.id,
            suite_name="support",
            dataset_version="v1",
            prompt_hash="h",
            model_id="mock/agentproof-mock-v1",
            provider="mock",
            status="completed",
        )
        # Ensure real agent_id FK exists
        from agentproof.db.models import Agent

        agent = await s.scalar(select(Agent).where(Agent.tenant_id == tenant.id))
        assert agent is not None
        run.agent_id = agent.id
        s.add(run)
        await s.flush()
        rev = JudgeReview(
            tenant_id=tenant.id,
            run_id=run.id,
            case_id="en-ord-01",
            judge_scores_json={"gemini": 0.9, "groq": 0.4},
            status="pending",
        )
        s.add(rev)
        await s.commit()
        rev_id = rev.id

    r_list = await client.get("/reviews?status=pending", headers=_hdr("viewer"))
    assert r_list.status_code == 200 and r_list.json()["count"] == 1

    r_res = await client.post(
        f"/reviews/{rev_id}",
        json={"human_label": 1, "reviewer_note": "Gemini was correct"},
        headers=_hdr("operator"),
    )
    assert r_res.status_code == 200 and r_res.json()["status"] == "resolved"

    # Online judge + drift helper works cleanly
    async with sf() as s:
        tenant = await s.scalar(select(Tenant).where(Tenant.slug == "acme-india"))
        assert tenant is not None
        tid = tenant.id
    oj = await online_judge_and_drift_check(
        sf, tid, "Where is ORD-101?", "wrong answer", ["shipped", "boAt"], [0.4, 0.4, 0.4, 0.4], baseline_mean=0.9
    )
    assert oj["drift_detected"] is True
