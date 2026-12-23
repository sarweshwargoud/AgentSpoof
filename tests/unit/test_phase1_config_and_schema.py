# ==========================================================
# FILE: tests/unit/test_phase1_config_and_schema.py
# PURPOSE: Verify Phase 1 configs, integer micro-dollars, Alembic migrations & seed idempotency
# PART OF FLOW: Step 1 of 6 (Phase 1 gate verification)
# CALLED BY: pytest
# CALLS: agentproof.config, alembic, scripts.seed
# ==========================================================

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from scripts.seed import seed_database
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentproof.config import (
    DEFAULT_CONFIG_DIR,
    ModelPricing,
    load_gate_config,
    load_pricing_config,
    load_providers_config,
)
from agentproof.db.models import Agent, Budget, CostLedger, IdempotencyRecord, Tenant, Trace

EXPECTED_TABLES = {
    "tenants",
    "api_keys",
    "agents",
    "traces",
    "spans",
    "budgets",
    "cost_ledger",
    "idempotency_keys",
    "eval_runs",
    "eval_results",
    "judge_reviews",
    "guardrail_events",
    "outbox_events",
    "alert_events",
}


# ---- SECTION: Config Validation Tests ----
@pytest.mark.unit
def test_pricing_config_uses_exact_integer_micro_dollars() -> None:
    # [TEST][MONEY] Every rate in pricing.yaml must be an int (never float).
    pricing = load_pricing_config(DEFAULT_CONFIG_DIR)
    assert pricing.reasoning_billed_as_output is True
    assert "gemini/gemini-2.5-flash" in pricing.models
    assert "groq/llama-3.3-70b-versatile" in pricing.models
    for model_id, rate in pricing.models.items():
        assert isinstance(rate.input_microusd_per_1m, int), f"{model_id} input rate must be int"
        assert isinstance(rate.cached_input_microusd_per_1m, int), f"{model_id} cached rate must be int"
        assert isinstance(rate.output_microusd_per_1m, int), f"{model_id} output rate must be int"
        assert rate.cached_input_microusd_per_1m <= rate.input_microusd_per_1m


@pytest.mark.unit
def test_pricing_rejects_float_money() -> None:
    # [TEST][MONEY] Rejecting float inputs catches accidental $0.30 style edits in YAML.
    with pytest.raises(ValidationError):
        ModelPricing(
            provider="gemini",
            input_microusd_per_1m=300000.5,  # type: ignore[arg-type]
            cached_input_microusd_per_1m=75000,
            output_microusd_per_1m=2500000,
        )


@pytest.mark.unit
def test_providers_and_gate_configs_valid() -> None:
    # [TEST][FREE-TIER] Fallback chain must contain Groq -> Gemini -> Mock.
    providers = load_providers_config(DEFAULT_CONFIG_DIR)
    assert providers.fallback_order == ["groq", "gemini", "mock"]
    assert providers.providers["groq"].rpm > 0
    assert providers.providers["gemini"].rpm > 0

    gate = load_gate_config(DEFAULT_CONFIG_DIR)
    assert gate.budget.soft_warn_pct == 80
    assert gate.budget.hard_block_pct == 100
    assert gate.regression_gate.significance_alpha == 0.05


# ---- SECTION: Alembic Migration & Constraint Tests ----
def _make_alembic_config(db_url: str) -> Config:
    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


@pytest.mark.unit
def test_alembic_upgrade_downgrade_upgrade_cycle(tmp_path: Path) -> None:
    # [TEST] Proves migration 0001 creates all 14 tables, indexes, and cleanly reverses.
    db_file = tmp_path / "migration_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(db_url)

    # Step 1: Upgrade to head and inspect tables + key indexes
    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    insp = inspect(engine)
    assert EXPECTED_TABLES.issubset(set(insp.get_table_names()))

    trace_indexes = {idx["name"] for idx in insp.get_indexes("traces")}
    assert "ix_traces_tenant_created" in trace_indexes

    # Step 2: Downgrade to base (all tables dropped cleanly)
    command.downgrade(cfg, "base")
    insp_after_down = inspect(engine)
    assert set(insp_after_down.get_table_names()) & EXPECTED_TABLES == set()

    # Step 3: Upgrade back to head
    command.upgrade(cfg, "head")
    insp_reup = inspect(engine)
    assert EXPECTED_TABLES.issubset(set(insp_reup.get_table_names()))
    engine.dispose()


@pytest.mark.unit
def test_seed_script_is_idempotent(tmp_path: Path) -> None:
    # [TEST] Running seed twice must create zero duplicate tenants, keys, agents, or budgets.
    db_file = tmp_path / "seed_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    command.upgrade(_make_alembic_config(db_url), "head")

    first = seed_database(db_url)
    second = seed_database(db_url)
    assert first == second
    assert first == {"tenants": 2, "api_keys": 4, "agents": 2, "budgets": 2}


@pytest.mark.unit
def test_unique_constraints_prevent_duplicates(tmp_path: Path) -> None:
    # [TEST] DB-level uniqueness backs up app-level idempotency & ledger safety.
    db_file = tmp_path / "constraints_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    command.upgrade(_make_alembic_config(db_url), "head")

    engine = create_engine(db_url)
    with Session(engine) as session:
        t = Tenant(slug="t1", name="Tenant One")
        session.add(t)
        session.flush()
        a = Agent(tenant_id=t.id, name="bot")
        session.add(a)
        session.flush()

        # Duplicate trace_id for same tenant must raise IntegrityError
        session.add(Trace(tenant_id=t.id, agent_id=a.id, trace_id="tr-1", payload_hash="aaa"))
        session.flush()
        session.add(Trace(tenant_id=t.id, agent_id=a.id, trace_id="tr-1", payload_hash="bbb"))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

    with Session(engine) as session:
        t = Tenant(slug="t2", name="Tenant Two")
        session.add(t)
        session.flush()
        # Duplicate cost_ledger idempotency_key must raise IntegrityError
        session.add(
            CostLedger(
                tenant_id=t.id,
                month_key="2026-12",
                idempotency_key="idem-1",
                source="trace",
                reference_id="tr-1",
                model="mock/agentproof-mock-v1",
                amount_microusd=100,
            )
        )
        session.flush()
        session.add(
            CostLedger(
                tenant_id=t.id,
                month_key="2026-12",
                idempotency_key="idem-1",
                source="trace",
                reference_id="tr-1",
                model="mock/agentproof-mock-v1",
                amount_microusd=100,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

    with Session(engine) as session:
        t = Tenant(slug="t3", name="Tenant Three")
        session.add(t)
        session.flush()
        # Negative budget must fail CHECK constraint
        session.add(Budget(tenant_id=t.id, month_key="2026-12", limit_microusd=-1))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

    with Session(engine) as session:
        t = Tenant(slug="t4", name="Tenant Four")
        session.add(t)
        session.flush()
        # Duplicate (tenant_id, key, path) in idempotency_keys must raise IntegrityError
        session.add(
            IdempotencyRecord(
                tenant_id=t.id,
                idempotency_key="k1",
                request_path="/evals",
                request_hash="h1",
                response_status=202,
            )
        )
        session.flush()
        session.add(
            IdempotencyRecord(
                tenant_id=t.id,
                idempotency_key="k1",
                request_path="/evals",
                request_hash="h1",
                response_status=202,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

    engine.dispose()
