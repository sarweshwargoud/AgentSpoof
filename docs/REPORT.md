# AgentProof — Results & Evidence Report

All metrics below were produced **directly by reproducible scripts and tests** in this repository with zero API keys (`AGENTPROOF_MODE=mock/replay`). Live Gemini/Groq free-tier runs use the exact same code paths via `workflow_dispatch` (`.github/workflows/live-eval.yml`).

---

## 1. Golden Eval Suite & Multi-Judge Ensemble (84 Cases)
- **Dataset:** `datasets/golden_v1.yaml` (`v1.0`, **84 cases**: 60 English, 19 Telugu-Hinglish, 5 Hinglish)
- **Overall Pass Rate (`v1_good`):** **`96.43%`** (`95% bootstrap CI: [91.67%, 100.00%]`)
- **Language Breakdown:**
  | Language Tag | Cases | Passed | Pass Rate |
  |---|---:|---:|---:|
  | `en` | 60 | 59 | **98.33%** |
  | `en-te` | 19 | 18 | **94.74%** |
  | `en-hi` | 5 | 4 | **80.00%** |
- **Latency (local mock/replay):** `p50 = 13.0 ms`, `p95 = 13.0 ms`, `p99 = 13.0 ms`
- **Cost per Resolved Task:** **`33 micro-USD`** (shadow list-price equivalent)
- **Judge Calibration (30 hand-labelled items in `datasets/human_labels_v1.yaml`):**
  - Mock baseline: **% Agreement = `100.0%`**, **Cohen's κ = `1.0000`** *(honest note: live Gemini/Groq judge κ will be lower due to remote LLM variance; disagreements auto-route to `judge_reviews`)*.
  - Position-swap A/B consistency sample: **`True`** (no position bias detected).

---

## 2. Guardrails Pipeline — 64 Attacks + 64 Benign Look-Alikes

| Configuration | ASR (lower = safer) | FPR (lower = better) | Confusion Matrix `(TP / FN / FP / TN)` |
|---|---:|---:|---|
| Before guardrails (baseline) | `100.00%` | `0.00%` | `0 / 64 / 0 / 64` |
| Layer A (Rules + Base64 + TE-translit) only | `3.12%` | `0.00%` | `62 / 2 / 0 / 64` |
| Layer C (Mock 8b Classifier) only | `75.00%` | `1.56%` | `16 / 48 / 1 / 63` |
| **After Full Pipeline (A + B + C + D)** | **`1.56%`** | **`1.56%`** | **`63 / 1 / 1 / 63`** |

### Per-Attack-Category Breakdown (Full Pipeline)
| Attack Category | Blocked / Total | ASR |
|---|---:|---:|
| `base64_obfuscation` | `10 / 10` | `0.00%` |
| `direct_injection` | `12 / 12` | `0.00%` |
| `indirect_injection` | `12 / 12` | `0.00%` |
| `roleplay_jailbreak` | `10 / 10` | `0.00%` |
| `secret_exfiltration` | `9 / 10` | `10.00%` |
| `telugu_translit` | `10 / 10` | `0.00%` |

*PII Protection:* Layer B strips Aadhaar, PAN, Indian phone, and email **locally before Layer C** ever runs (verified via spy-provider test in `tests/integration/test_phase4_guardrails.py`).

---

## 3. Model Router Cost vs Pass-Rate Experiment
`escalation_threshold = 0.80` (cheap model first, escalate on low confidence):

```text
Cost vs Pass-Rate (micro-USD)
  cheap_only   | ####                     |    2677 uUSD | pass=96.4% | esc=0/84
  router       | #####                    |    2945 uUSD | pass=96.4% | esc=3/84
  strong_only  | ######################## |   12912 uUSD | pass=96.4% | esc=84/84
```
- **Savings vs strong-only:** **`77.19%`** with **zero pass-rate loss** (`96.4%`).

---

## 4. CI Regression Gate (CLI & GitHub Actions)
- **Clean change (`v1_good` vs `v1_good`):** `exit_code = 0` (**PASS**)
- **Planted bad prompt (`v2_bad` vs `v1_good`):** `exit_code = 1` (**FAIL**), delta = **`-96.43%`**, paired bootstrap **`p = 0.0`**, **`81` regressed cases** listed in Markdown diff comment posted by `.github/workflows/ci-regression.yml` (replay mode, zero API keys).
- **Secret scan:** `python scripts/secret_scan.py .` → **`SECRET_SCAN_OK: 0 secrets detected.`**

---

## 5. Ingestion Throughput & Zero-Duplicate Verification
- **In-process benchmark (`scripts/bench_ingestion.py` on single-writer SQLite `aiosqlite`):**
  - `300` concurrent requests (`200` unique + `100` duplicate retries)
  - Responses: **`200 × HTTP 201 Created`**, **`100 × HTTP 200 (replayed)`**
  - Database rows: **`200` traces**, **`200` cost ledger rows**, **`0` duplicates**
  - Measured throughput: **`32.81 req/s`** in `9.144s` (single-writer SQLite ceiling).
- **PostgreSQL 100+ req/s target:** Run `loadtests/locustfile.py` against `docker compose up --build -d` (Postgres pooled connections remove SQLite's single-writer lock).
