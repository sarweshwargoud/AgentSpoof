# ==========================================================
# FILE: src/agentproof/config.py
# PURPOSE: Load and validate env vars + YAML configs (pricing, providers, gate)
# PART OF FLOW: Step 1 of 6 (shared configuration consumed by every layer)
# CALLED BY: api, workers, providers, cost engine, eval runner, seed script
# CALLS: pydantic_settings, yaml, pathlib
# ==========================================================

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ---- SECTION: Project Root Discovery ----
# [WHY] Computing the repo root relative to this file means config loading works
# whether you run pytest from root, a subfolder, Docker, or a CI runner.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_DIR = PROJECT_ROOT / "config"


# ---- SECTION: Pricing YAML Schema (Integer Micro-Dollars Only) ----
# Micro-dollar = 1 / 1,000,000 of a US Dollar ($1.00 = 1,000,000 micro-dollars).
# Example: 1,000 tokens at $0.30/1M = 300 micro-dollars (exact integer, zero float error).
class ModelPricing(BaseModel):
    # WHAT: Per-model token rate card pinned in config/pricing.yaml.
    # WHY: In Indian fintech/SaaS billing (think Razorpay paise instead of rupees),
    #      you NEVER store money as float. Integer micro-dollars prevent rounding leaks.
    # INPUT -> OUTPUT: dict from YAML -> validated ModelPricing object (rejects floats!).
    provider: str
    input_microusd_per_1m: int = Field(ge=0)
    cached_input_microusd_per_1m: int = Field(ge=0)
    output_microusd_per_1m: int = Field(ge=0)
    tier: Literal["cheap", "standard"] = "standard"
    is_free_tier_shadow: bool = True

    @model_validator(mode="before")
    @classmethod
    def _reject_float_money(cls, data: object) -> object:
        # [MONEY] Pydantic v2 coerces 100.0 -> 100 in some modes; reject floats explicitly!
        if isinstance(data, dict):
            for key in (
                "input_microusd_per_1m",
                "cached_input_microusd_per_1m",
                "output_microusd_per_1m",
            ):
                if key in data and isinstance(data[key], float):
                    raise ValueError(
                        f"Money field '{key}' must be an integer micro-dollar value, got float."
                    )
        return data


class PricingConfig(BaseModel):
    # WHAT: Root container for config/pricing.yaml.
    # WHY: Centralizes rounding and reasoning-token billing rules across the entire app.
    # INPUT -> OUTPUT: parsed YAML dict -> validated PricingConfig.
    schema_version: str
    unit: str
    effective_date: str
    rounding_mode: Literal["ceil", "floor", "half_up"] = "ceil"
    reasoning_billed_as_output: bool = True
    models: dict[str, ModelPricing]


# ---- SECTION: Provider Free-Tier YAML Schema ----
# Token bucket = rate limiter that refills tokens steadily at RPM/TPM and blocks/waits
# when empty. Example: 20 RPM lets bursts use saved tokens, then spaces out calls.
# Circuit breaker = safety switch that stops calling a broken API after N failures
# so requests immediately fall back (like an MCB tripping during a power surge in India).
class CacheConfig(BaseModel):
    # WHAT: Response cache toggle and expiration time.
    # WHY: Rerunning an eval on the same prompt costs 0 free-tier API calls.
    # INPUT -> OUTPUT: YAML cache block -> CacheConfig.
    enabled: bool = True
    ttl_seconds: int = Field(gt=0)


class RetryConfig(BaseModel):
    # WHAT: Exponential backoff + jitter settings for 429/5xx errors.
    # WHY: Jitter (random +/- delay) stops all workers retrying at the exact same millisecond.
    # INPUT -> OUTPUT: YAML retry block -> RetryConfig.
    max_attempts: int = Field(ge=1, le=10)
    base_delay_seconds: float = Field(gt=0)
    max_delay_seconds: float = Field(gt=0)
    jitter_ratio: float = Field(ge=0.0, le=1.0)


class CircuitBreakerConfig(BaseModel):
    # WHAT: Thresholds for opening, probing (half-open), and closing the circuit breaker.
    # WHY: Protects latency when Groq or Gemini free tier starts returning errors.
    # INPUT -> OUTPUT: YAML circuit_breaker block -> CircuitBreakerConfig.
    failure_threshold: int = Field(ge=1)
    recovery_timeout_sec: float = Field(gt=0)
    half_open_successes: int = Field(ge=1)


class ProviderLimit(BaseModel):
    # WHAT: Per-provider model defaults and free-tier quotas (RPM/TPM/RPD).
    # WHY: [FREE-TIER] Quotas change often; keeping them in YAML avoids code edits.
    # INPUT -> OUTPUT: YAML provider entry -> ProviderLimit.
    default_model: str
    fast_model: str
    timeout_seconds: float = Field(gt=0)
    rpm: int = Field(gt=0)
    tpm: int = Field(gt=0)
    rpd: int = Field(gt=0)


class ProvidersConfig(BaseModel):
    # WHAT: Root container for config/providers.yaml.
    # WHY: Ensures fallback order always references configured providers (no typos!).
    # INPUT -> OUTPUT: parsed YAML dict -> validated ProvidersConfig.
    schema_version: str
    fallback_order: list[str]
    cache: CacheConfig
    retry: RetryConfig
    circuit_breaker: CircuitBreakerConfig
    providers: dict[str, ProviderLimit]

    @model_validator(mode="after")
    def _validate_fallback_order(self) -> ProvidersConfig:
        # [EDGE] Fail fast at startup if fallback_order names an unconfigured provider.
        if not self.fallback_order:
            raise ValueError("fallback_order cannot be empty.")
        missing = [p for p in self.fallback_order if p not in self.providers]
        if missing:
            raise ValueError(f"fallback_order references unknown providers: {missing}")
        return self


# ---- SECTION: Gate, Budget & Monitoring YAML Schema ----
class RegressionGateConfig(BaseModel):
    # WHAT: Statistical CI regression-gate thresholds.
    # WHY: Raw score drops mislead on small datasets; bootstrap CI + p-value catch real bugs.
    # INPUT -> OUTPUT: YAML regression_gate block -> RegressionGateConfig.
    confidence_level: float = Field(gt=0.5, lt=1.0)
    bootstrap_iterations: int = Field(ge=100)
    significance_alpha: float = Field(gt=0.0, lt=0.5)
    max_pass_rate_drop: float = Field(ge=0.0, le=1.0)
    max_cost_increase_ratio: float = Field(ge=0.0)
    fail_on_must_pass_regression: bool = True
    max_flaky_rate: float = Field(ge=0.0, le=1.0)


class BudgetConfig(BaseModel):
    # WHAT: Tenant monthly budget warning and hard-block policy.
    # WHY: A runaway agent loop in prod can burn lakhs overnight without hard caps.
    # INPUT -> OUTPUT: YAML budget block -> BudgetConfig.
    soft_warn_pct: int = Field(ge=1, le=99)
    hard_block_pct: int = Field(ge=1, le=100)
    default_monthly_limit_microusd: int = Field(gt=0)
    max_concurrent_eval_runs: int = Field(ge=1)

    @model_validator(mode="after")
    def _validate_thresholds(self) -> BudgetConfig:
        # [EDGE] Soft alert must fire strictly before hard block.
        if self.soft_warn_pct >= self.hard_block_pct:
            raise ValueError("soft_warn_pct must be strictly less than hard_block_pct.")
        return self


class ApiRateLimitConfig(BaseModel):
    # WHAT: Per-tenant API request limit defaults.
    # WHY: Stops one noisy tenant from starving others (noisy-neighbor protection).
    # INPUT -> OUTPUT: YAML api_rate_limit block -> ApiRateLimitConfig.
    requests_per_minute: int = Field(gt=0)
    burst_allowance: int = Field(ge=0)


class MonitoringConfig(BaseModel):
    # WHAT: Online trace sampling, drift detection, and attack-spike thresholds.
    # WHY: Judging 100% of live traffic blows free-tier quotas; sampling catches drift cheaply.
    # INPUT -> OUTPUT: YAML monitoring block -> MonitoringConfig.
    sample_rate: float = Field(gt=0.0, le=1.0)
    drift_window_size: int = Field(ge=5)
    drift_drop_threshold: float = Field(gt=0.0, le=1.0)
    attack_spike_threshold: int = Field(ge=1)
    attack_spike_window_seconds: int = Field(ge=10)


class GateConfig(BaseModel):
    # WHAT: Root container for config/gate.yaml.
    # WHY: Single validated source of truth for CI gates, budgets, and alerts.
    # INPUT -> OUTPUT: parsed YAML dict -> validated GateConfig.
    schema_version: str
    regression_gate: RegressionGateConfig
    budget: BudgetConfig
    api_rate_limit: ApiRateLimitConfig
    monitoring: MonitoringConfig


# ---- SECTION: Environment Settings (.env) ----
class Settings(BaseSettings):
    # WHAT: Reads runtime environment variables and `.env` safely via Pydantic.
    # WHY: [SECURITY] API keys live ONLY in env/.env, never hardcoded in Python source.
    # INPUT -> OUTPUT: os.environ + .env -> typed Settings instance.
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Runtime mode controls whether we use cassettes, mock, or live free-tier APIs
    agentproof_mode: Literal["replay", "mock", "live"] = "replay"
    agentproof_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"

    # [SECURITY] Keys default to empty string so tests pass without any key
    gemini_api_key: str = ""
    groq_api_key: str = ""

    # Database URLs (Postgres in Docker, SQLite supported for quick local tests)
    database_url: str = "sqlite+aiosqlite:///./agentproof_dev.db"
    database_sync_url: str = "sqlite:///./agentproof_dev.db"

    # Redis & response cache settings
    redis_url: str = "redis://localhost:6379/0"
    cache_backend: Literal["sqlite", "redis", "memory"] = "sqlite"
    cache_sqlite_path: str = ".agentproof_cache/llm_cache.db"

    # Auth, pepper & request safety limits
    api_key_pepper: str = "dev-only-change-me-in-prod-32chars"
    seed_admin_api_key: str = "ap_admin_demo_key_change_me"
    seed_operator_api_key: str = "ap_operator_demo_key_change_me"
    seed_viewer_api_key: str = "ap_viewer_demo_key_change_me"
    max_request_body_bytes: int = 1_048_576  # 1 MB ceiling prevents huge-payload DoS

    # Optional alerting destinations (empty = log-only safe default)
    alert_webhook_url: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    alert_email_to: str = ""

    # Dashboard settings
    dashboard_api_base_url: str = "http://localhost:8000"
    dashboard_login_password: str = "demo-dashboard-pass-change-me"

    # Optional config directory override (handy for tests)
    config_dir: Path = DEFAULT_CONFIG_DIR


# ---- SECTION: YAML Loader Helpers ----
def _read_yaml(path: Path) -> dict:
    # WHAT: Safely parses a YAML file into a dict.
    # WHY: [SECURITY] yaml.safe_load prevents arbitrary Python object execution.
    # INPUT -> OUTPUT: Path("config/pricing.yaml") -> dict.
    # Step 1: Ensure the file exists with a clear error message if missing.
    if not path.exists():
        raise FileNotFoundError(f"Required config file not found: {path}")
    # Step 2: Parse safely and verify top-level structure is a mapping.
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Config file {path} must contain a YAML mapping at top level.")
    return data


def load_pricing_config(config_dir: Path | None = None) -> PricingConfig:
    # WHAT: Loads and validates config/pricing.yaml.
    # WHY: Ensures pinned integer micro-dollar rates exist before any cost calculation.
    # INPUT -> OUTPUT: optional Path -> PricingConfig.
    base = config_dir or DEFAULT_CONFIG_DIR
    return PricingConfig.model_validate(_read_yaml(base / "pricing.yaml"))


def load_providers_config(config_dir: Path | None = None) -> ProvidersConfig:
    # WHAT: Loads and validates config/providers.yaml.
    # WHY: Checks fallback chain and token-bucket limits before calling any LLM.
    # INPUT -> OUTPUT: optional Path -> ProvidersConfig.
    base = config_dir or DEFAULT_CONFIG_DIR
    return ProvidersConfig.model_validate(_read_yaml(base / "providers.yaml"))


def load_gate_config(config_dir: Path | None = None) -> GateConfig:
    # WHAT: Loads and validates config/gate.yaml.
    # WHY: Guarantees budget boundary and regression thresholds are valid integers/ratios.
    # INPUT -> OUTPUT: optional Path -> GateConfig.
    base = config_dir or DEFAULT_CONFIG_DIR
    return GateConfig.model_validate(_read_yaml(base / "gate.yaml"))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    # WHAT: Cached singleton factory for environment settings.
    # WHY: Avoids re-reading `.env` on every HTTP request in FastAPI.
    # INPUT -> OUTPUT: () -> Settings.
    return Settings()
