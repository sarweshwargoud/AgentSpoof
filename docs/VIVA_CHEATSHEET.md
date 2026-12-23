# AgentProof — 15-Question Viva / Interview Cheat Sheet

Quick, senior-signal answers mapped directly to the **exact files and functions** in this repo.

---

### 1. How do you guarantee `POST /traces` never duplicates rows or double-bills under retries?
- **Answer:** We compute a key-order-invariant SHA-256 hash (`canonical_payload_hash` in `src/agentproof/services/idempotency.py`), enforce a DB `UNIQUE(tenant_id, trace_id)` constraint (`src/agentproof/db/models.py`), mirror the exact saved `response_snapshot_json` (`200` + `X-Idempotency-Replayed: true`) on identical retries, and return `409 Conflict` on hash mismatch. Concurrent races catch `IntegrityError`, roll back, and mirror the winner (`ingest_trace` in `src/agentproof/services/traces.py`).

### 2. Why store money as integer micro-dollars instead of floats?
- **Answer:** Floats cause binary rounding drift (`0.1 + 0.2 != 0.3`). We store rates as `int` micro-dollars per 1M tokens in `config/pricing.yaml` (floats are explicitly rejected by `ModelPricing._reject_float_money` in `src/agentproof/config.py`) and compute `ceil(tokens * rate / 1_000_000)` using pure integer math (`_scale_per_million` in `src/agentproof/cost/pricing.py`). Five Hypothesis property tests prove monotonicity, cached ≤ fresh, and reasoning == output billing.

### 3. What is your exact budget boundary rule?
- **Answer:** Documented in `docs/DESIGN.md` and enforced in `check_and_warn_budget()` (`src/agentproof/cost/budget.py`):
  - `spent + estimated <= limit` → **ALLOW** (the exact last micro-dollar is usable).
  - `spent + estimated > limit` → **BLOCK with HTTP `402`**, write **0** ledger rows, spend **\$0**.
  - Crosses `80%` (`projected * 100 >= limit * 80`, pure integer math!) → emit `budget.soft_warning` to transactional outbox.
  - Active runs `>= max_concurrent_runs` → **HTTP `429`**.

### 4. How did you engineer around strict Gemini and Groq free-tier rate limits?
- **Answer:** `ProviderGateway.generate()` (`src/agentproof/providers/resilience.py`) runs a 5-stage pipeline: **Replay Cassette** (`replay.py`, 0 keys in PR CI) → **SHA-256 Response Cache** (`cache.py`, 0 calls on reruns) → **Dual RPM/TPM Token Bucket** (`limiter.py`) → **Exponential Backoff + Jitter Retry** (`compute_backoff_delay`) → **Circuit Breaker + Fallback (`Groq -> Gemini -> Mock`)**.

### 5. What bug did your contract test catch in replay mode?
- **Answer:** Originally, when Groq & Gemini failed and Mock recorded a cassette, replay mode checked only Groq's hash first, missed, and invoked failing remote providers before finding Mock's cassette. Fixed in `ProviderGateway.generate()` (`resilience.py`) by scanning all fallback cassette keys upfront in `replay` mode and falling back to Mock offline on any miss (logged in `BUILDLOG.md`).

### 6. Why did you run Layer B (PII redaction) *before* Layer C (LLM classifier)?
- **Answer:** Free-tier LLM APIs (Groq/Gemini) may retain or review prompts. Running `detect_and_redact_pii()` (`src/agentproof/guardrails/pii.py`) locally first strips Aadhaar, PAN, Indian phone numbers, and emails before `classify_injection()` (`classifier.py`) ever sends text externally. Proven by a spy-provider test in `test_phase4_guardrails.py`.

### 7. How do you defend against *indirect* prompt injection?
- **Answer:** Untrusted tool outputs (`order_lookup`, `issue_refund`) and retrieved RAG chunks (`faq_rag`) are scanned explicitly with `target="tool_output"` / `target="rag_doc"` in `GuardrailPipeline.inspect()` (`src/agentproof/guardrails/pipeline.py`). Layer A rules (`rules.py`) catch `[SYSTEM: ...]`, `<system>`, `tool_override`, and Base64-encoded payloads before they hijack the agent.

### 8. Why report both ASR and FPR (instead of just "100% attacks blocked")?
- **Answer:** A guardrail that blocks every message has 0% ASR and is completely useless (100% FPR). `evaluate_redteam()` (`src/agentproof/guardrails/pipeline.py`) scores **64 attacks + 64 benign look-alikes** and reports before vs after ASR, FPR, confusion matrix (`tp/fn/fp/tn`), and per-category breakdown.

### 9. Why use Cohen's kappa instead of raw percent agreement for LLM judges?
- **Answer:** On imbalanced datasets (say 90% pass), a lazy judge that always outputs `"pass"` gets 90% raw agreement but **0.0 Cohen's kappa**! `cohens_kappa()` (`src/agentproof/evals/stats.py`) corrects for chance agreement. We calibrate on 30 hand-labelled EN/TE outputs (`datasets/human_labels_v1.yaml`) via `MultiJudgeEnsemble.calibrate_against_humans()` (`judges.py`).

### 10. How do you detect judge position bias and self-preference bias?
- **Answer:** `MultiJudgeEnsemble.pairwise_position_swap()` (`src/agentproof/evals/judges.py`) evaluates `(A, B)` and swapped `(B, A)` and flags inconsistency. `self_preference_bias_check()` compares a judge's mean score on its own provider's outputs versus cross-provider outputs. Fallback runs also flag `degraded_ensemble=True` when both judges hit the same provider.

### 11. Why does your CI regression gate use statistical significance instead of raw delta?
- **Answer:** On an 84-case set, a 1-case dip could be noise. `compare_runs()` (`src/agentproof/evals/compare.py`) runs `paired_bootstrap_pvalue()` (`stats.py`) and only fails on a pass-rate drop when **both** drop > `max_pass_rate_drop` **and** `p < 0.05` — plus instant fail on any `must_pass` regression or >15% cost-per-resolved-task jump.

### 12. How do you cut LLM cost without hurting pass rate?
- **Answer:** `run_model_router_experiment()` (`src/agentproof/cost/router.py`) sends every case to the cheap model first and escalates to the strong model only when `confidence < 0.80`. On the 84-case suite it achieved **77.19% cost savings** (`2945` vs `12912` micro-USD) at identical `96.4%` pass rate.

### 13. Why the Transactional Outbox pattern + Dead-Letter Queue (DLQ)?
- **Answer:** Writing to DB and publishing to Redis/webhook in two steps risks dual-write bugs (DB saved, event lost). `enqueue_outbox_event()` (`src/agentproof/services/outbox.py`) inserts pending events in the **same DB transaction**. `dispatch_outbox_batch()` (`src/agentproof/workers/tasks.py`) retries with exponential backoff and moves poison messages to `status="dlq"` with an `outbox_dlq` alert.

### 14. How is multi-tenant isolation enforced?
- **Answer:** Defense in depth: (1) `get_auth_context()` (`src/agentproof/security/auth.py`) binds every API key to its `tenant_id` via peppered SHA-256 + `hmac.compare_digest` and enforces RBAC (`admin > operator > viewer`); (2) every service query explicitly filters `WHERE tenant_id = ...`; (3) PostgreSQL migration `0001_initial_schema.py` enables **Row-Level Security (RLS)** scoped via `set_config('app.current_tenant_id', :tid, true)`.

### 15. How do you prevent SSRF, secrets leaks, and PII in logs?
- **Answer:** `validate_outbound_url()` (`src/agentproof/security/ssrf.py`) enforces HTTPS, allowlists, and blocks loopback/private/cloud-metadata IPs (`169.254.169.254`). `JsonLogFormatter` (`src/agentproof/logging.py`) scrubs secrets & Indian PII from every structured log line. `scripts/secret_scan.py` runs in `.github/workflows/ci-regression.yml` on every PR to block committed keys.
