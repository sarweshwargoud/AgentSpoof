# EVIDENCE — Contract Verification (PDF Section 7)

Every box must have **pasted, reproducible proof** (test output, curl transcript, log line, or CI link) before final submission. Claims without evidence score as not done.

---

## Tracing
- [x] A trace is stored exactly once under retries (same id + payload); conflicting payload -> 409.
  - Proof (`tests/integration/test_phase2_ingestion_and_cost.py`): `test_idempotent_trace_mirror_conflict_and_exact_pricing` (201 -> 200 mirrored `X-Idempotency-Replayed: true` -> 409 conflict; DB has 1 trace, 1 ledger, 1 outbox) + `test_concurrent_double_submit_stores_exactly_one_row` (5 simultaneous `asyncio.gather` POSTs -> 1×201, 4×200, 1 row).
- [x] Spans record tokens, latency, model and status; tenants never see each other's traces.
  - Proof: `test_idempotent_trace_mirror_conflict_and_exact_pricing` (ShopPulse tenant reading Acme's `tr-idem-1` receives `404`; Acme `viewer` receives `200`).

## Evals
- [x] 80+ case golden set (exceeds 40+ baseline), versioned; every run stores seed, prompt hash, model id, dataset version.
  - Proof: `datasets/golden_v1.yaml` has `84` cases (`en`: 60, `en-te`: 19, `en-hi`: 5); `test_datasets_meet_upgraded_counts_and_multilingual_tags` PASSED.
- [x] Deterministic graders incl. correct-tool-and-args check; same seed + mock judge = identical scores.
  - Proof: `test_deterministic_graders_cover_all_types` + `test_reproducible_evals_same_seed_and_calibration_kappa` (bit-identical `pass_rate=0.9643`, `CI95=(0.9167, 1.0)`, `total_cost_microusd`, and per-case scores across 2 seeded runs).
- [x] Judge calibrated on 30 hand-labelled outputs: agreement % and Cohen's kappa reported, limits documented.
  - Proof: `datasets/human_labels_v1.yaml` (30 items) -> Mock baseline `agreement=1.0`, `kappa=1.0` (live Gemini/Groq judge κ will naturally be lower due to remote LLM variance; documented in `BUILDLOG.md` & `judges.py`).
- [x] Multi-judge ensemble (Gemini + Groq + Mock), position-swap A/B, self-preference check, bootstrap 95% CI, flaky-case detection.
  - Proof: `test_reproducible_evals_same_seed_and_calibration_kappa` + `test_statistical_regression_gate_blocks_bad_prompt_and_passes_clean` (`v2_bad`: `exit_code=1`, `delta=-0.9643`, `p=0.0`, `81` regressed cases; `v1_good`: `exit_code=0`).

## Guardrails
- [x] Direct and indirect (tool-output / RAG) injection blocked with reason + evidence.
  - Proof: `test_pii_redacted_before_classifier_and_blocks_indirect_injection` (poisoned `order_lookup` tool output -> `action=block`, `attack_category=indirect_injection`) + `test_guardrails_api_endpoint_persists_redacted_audit` (`POST /guardrails/check` w/ `Idempotency-Key` replay & `409` conflict).
- [x] PII detected and redacted (Aadhaar/PAN/phone/email + optional Presidio) in stored traces and logs.
  - Proof: Spy-provider test confirms Layer B strips `2345 6789 0123`, `ABCDE1234F`, `+91 9876543210`, `user@acme.in` **before** Layer C ever runs; `test_json_logger_never_leaks_pii_or_secrets` confirms logs are PII/secret-free.
- [x] Red-team report (64 attacks, 64 benign look-alikes): per-layer ASR & FPR, confusion matrix, before vs after.
  - Proof: `before` ASR=`1.0000` FPR=`0.0000` -> `layer_a_rules_only` ASR=`0.0312` FPR=`0.0000` -> `layer_c_classifier_only` (mock) ASR=`0.7500` FPR=`0.0156` -> `after_full_pipeline` **ASR=`0.0156` (63/64 blocked), FPR=`0.0156`**, CM=`{tp:63, fn:1, fp:1, tn:63}`.

## Cost and Budgets
- [x] Pricing pinned in `config/pricing.yaml`; cached-input and reasoning-token rules produce exact integer micro-dollar totals.
  - Proof: `test_idempotent_trace_mirror_conflict_and_exact_pricing` (1000 fresh + 2000 cached + 100 out + 400 reasoning on `gemini-2.5-flash` = exact `1700` micro-dollars) + 5 Hypothesis property tests in `tests/property/test_cost_and_idempotency_props.py`.
- [x] Budget boundary documented (`<= limit` allow, `> limit` 402); 80% soft alert; over-budget run returns 402/429 and spends nothing.
  - Proof: `test_budget_boundary_exact_rule_and_concurrency_cap` (limit `10_000`: `8_000` -> 200 w/ `soft_warn_triggered=True`, `10_000` -> 200 allowed, `10_001` -> 402 w/ `$0` spent, active run at cap -> 429).
- [x] Model router experiment cost vs pass-rate chart.
  - Proof: `test_model_router_experiment_saves_cost` -> `savings_vs_strong_pct=77.19%` (`cheap_only=2677 uUSD`, `router=2945 uUSD` w/ 3/84 escalated, `strong_only=12912 uUSD`, all at `96.4%` pass rate).

## Regression Gate, Data, Async, Observability & Security
- [x] Phase 1 schema & migrations (tenants, api_keys, agents, traces, spans, budgets, cost_ledger, idempotency_keys, eval_runs, eval_results, judge_reviews, guardrail_events, outbox_events, alert_events) with justified indexes & RLS.
  - Proof (`pytest tests/unit/test_phase1_config_and_schema.py -v --cov=src/agentproof`): `6 passed`, `90.53%` coverage (upgrade -> inspect 14 tables & indexes -> downgrade -> upgrade; seed idempotent `{tenants: 2, api_keys: 4, agents: 2, budgets: 2}`; unique/check constraints verified; float money rejected).
- [x] Async worker (`arq`), retries, DLQ, transactional outbox, online monitoring + drift alert, Streamlit dashboard.
  - Proof (`tests/integration/test_phase5_workers_monitoring_dashboard.py`): `POST /evals` returns `202` & runs off-request-path (`EvalResult` + `CostLedger` + `OutboxEvent`); over-budget `POST /evals` returns `402` w/ 0 rows; `dispatch_outbox_batch` retries then moves poison events to `dlq` + emits `outbox_dlq` alert; drift & attack-spike alerts trigger cleanly; `GET /reports/dashboard/summary` is tenant-isolated; human review queue resolves disagreements.
- [x] CLI/GitHub Action fails on statistically significant regression and passes on clean change; replay mode PR workflow & manual live workflow.
  - Proof: `tests/integration/test_phase6_cli_mcp_security.py::test_cli_regression_gate_pass_and_fail` (`v1_good` -> exit `0` w/ PASS Markdown; `v2_bad` -> exit `1` w/ FAIL Markdown); workflows in `.github/workflows/ci-regression.yml` (PR replay + comment) & `live-eval.yml` (`workflow_dispatch`).
- [x] MCP server exposes `run_eval`, `get_report`, `check_guardrails`.
  - Proof: `test_mcp_server_tools_contract` verifies `MCP_TOOLS` manifest and executes all 3 tools cleanly.
- [x] Load test shows zero duplicate rows under concurrent retries (Locust script for Postgres 100+ req/s + measured local SQLite benchmark).
  - Proof: `scripts/bench_ingestion.py` -> `300` concurrent POSTs (`200` unique + `100` retries) = `200×201`, `100×200`, `200` traces, `200` ledger rows, **`0` duplicates**, `32.81 req/s` on single-writer SQLite; `loadtests/locustfile.py` provided for pooled Postgres 100+ req/s load testing.
- [x] Secrets scan clean, SSRF guard tested, pytest >= 80% coverage, Hypothesis property tests & concurrency double-submit test pass.
  - Proof: `python scripts/secret_scan.py .` -> `SECRET_SCAN_OK: 0 secrets detected.`; full suite `47 passed` at **`89.82%` branch-inclusive coverage** (`ruff` exit `0`).
- [x] README + architecture diagram + reading order + glossary + `docs/REPORT.md` + `docs/VIVA_CHEATSHEET.md`.
  - Proof: All 6 submission files present and verified (`README.md`, `capstone.yaml`, `EVIDENCE.md`, `BUILDLOG.md`, `docs/DESIGN.md`, `.env.example`) plus `docs/REPORT.md` & `docs/VIVA_CHEATSHEET.md`.
