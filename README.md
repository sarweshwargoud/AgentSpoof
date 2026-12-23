# AgentProof — Eval, Guardrail & Cost Gateway for Production AI Agents

> Anyone can demo an agent. Almost nobody can **prove** it works, stays safe, fits a budget, and blocks regressions in CI.

Built with **Gemini (`gemini-2.5-flash` / `flash-lite`)** and **Groq (`llama-3.3-70b-versatile` / `llama-3.1-8b-instant`)** free tiers in mind — featuring caching, token-bucket rate limiting, circuit breaker fallback (`Groq -> Gemini -> Mock`), and zero-key **replay mode** for deterministic tests and PR CI.

---

## Architecture Flow

```text
  [Agent / Client]    [CLI / GitHub Actions]    [MCP Client]    [Streamlit UI]
         |                      |                    |                 |
         +----------------------+--------------------+-----------------+
                                |
                                v
  +----------------------------------------------------------------------+
  | FastAPI Gateway (auth + RBAC + tenant RLS + rate limit + 413 guard)  |
  | JSON logs (trace_id, PII-free) | /health | /ready | /metrics         |
  +----------------------------------------------------------------------+
     |                  |                  |                  |
  POST /traces      POST /evals     POST /guardrails     GET /reports
  (idempotent,      (202 + budget   (B:PII -> A:rules    /reviews
   409 conflict)     402 / 429)      -> C:8b -> D:out)   /dashboard
     |                  |                  |                  |
     v                  v                  v                  v
  Postgres (14 tables, RLS, CostLedger, Outbox)  <-->  Redis / arq worker
                                                           |
                                   +-----------------------+
                                   v
                   EvalRunner (84 cases EN/TE/HI) + MultiJudgeEnsemble
                   (Gemini + Groq + Mock | κ | pos-swap | bootstrap CI)
                                   |
                                   v
                   ProviderGateway: Replay -> Cache -> Token Bucket
                                    -> Retry (jitter) -> CB -> Fallback
```

---

## Quick Start (One Command)

### Option A — Docker Compose (Postgres + Redis + API + Worker + Dashboard)
```bash
cp .env.example .env
docker compose up --build -d
```
- API Docs: `http://localhost:8000/docs`
- Dashboard: `http://localhost:8501` *(default login password in `.env.example`)*
- Prometheus Metrics: `http://localhost:8000/metrics`

### Option B — Local Zero-Docker Dev & Tests (0 API keys needed!)
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate   |   Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head
python scripts/seed.py
pytest --cov=src/agentproof --cov-fail-under=80
```

### Run CLI Commands
```bash
agentproof run --suite support --baseline main --prompt v1_good --mode mock   # exits 0 (PASS)
agentproof run --suite support --baseline main --prompt v2_bad  --mode mock   # exits 1 (FAIL)
agentproof redteam                                                            # 64+64 ASR/FPR JSON
agentproof router --threshold 0.80                                            # Cost vs pass-rate chart
python scripts/secret_scan.py .                                               # Verify 0 leaked keys
python scripts/bench_ingestion.py                                             # Load test (0 dupes)
```

---

## Read the Code in This Order (Beginner Learning Path)
1. [docs/DESIGN.md](docs/DESIGN.md) — Architecture, data model, exact budget rule & OWASP threat model.
2. [config/pricing.yaml](config/pricing.yaml), [config/providers.yaml](config/providers.yaml), [config/gate.yaml](config/gate.yaml) — Pinned rates, free-tier limits & gate thresholds.
3. [src/agentproof/db/models.py](src/agentproof/db/models.py) — All 14 SQLAlchemy tables & indexes.
4. [src/agentproof/cost/pricing.py](src/agentproof/cost/pricing.py) & [src/agentproof/cost/budget.py](src/agentproof/cost/budget.py) — Exact integer micro-dollars & `<= limit` / `> limit` `402` rule.
5. [src/agentproof/services/traces.py](src/agentproof/services/traces.py) — Idempotent ingestion, payload hash mirror vs `409` conflict, concurrent race safety.
6. [src/agentproof/providers/resilience.py](src/agentproof/providers/resilience.py) — Token bucket, retry backoff+jitter, circuit breaker, cache, replay & fallback.
7. [src/agentproof/agent/support_agent.py](src/agentproof/agent/support_agent.py) — Tool-calling EN/TE/Hinglish agent with local cosine RAG & OTel spans.
8. [src/agentproof/evals/runner.py](src/agentproof/evals/runner.py), [judges.py](src/agentproof/evals/judges.py), [stats.py](src/agentproof/evals/stats.py), [compare.py](src/agentproof/evals/compare.py) — Eval engine, κ calibration, bootstrap CI & statistical CI gate.
9. [src/agentproof/guardrails/pipeline.py](src/agentproof/guardrails/pipeline.py) — Layered defense (`B -> A/D -> C`) and red-team ASR/FPR evaluator.
10. [src/agentproof/workers/tasks.py](src/agentproof/workers/tasks.py) & [src/agentproof/services/monitoring.py](src/agentproof/services/monitoring.py) — Async worker, outbox DLQ & drift/attack-spike alerts.
11. [src/agentproof/cli.py](src/agentproof/cli.py) & [src/agentproof/mcp_server.py](src/agentproof/mcp_server.py) — CI gate CLI & MCP tools.

---

## Glossary
| Term | Plain-English Meaning |
|---|---|
| **Trace / Span** | One full agent run / one step inside it (`llm`, `tool`, `retrieval`, `guardrail`). |
| **Idempotency Key** | Request ID letting retries safely return the original result without duplicating rows or billing twice. |
| **Micro-dollar** | 1 / 1,000,000 of a US Dollar (`$1.00 = 1,000,000`). Stored as `int` — never `float`. |
| **Cached Input Tokens** | Prompt tokens served from provider cache at a cheaper rate. |
| **Reasoning Tokens** | Hidden thinking tokens billed at the output token rate. |
| **Token Bucket** | Rate limiter refilling at RPM/TPM steadily so free tiers don't return `429` storms. |
| **Circuit Breaker** | Safety switch skipping a failing API after N consecutive errors (`closed -> open -> half_open`). |
| **Cohen's Kappa ($\kappa$)** | Inter-rater agreement corrected for chance (`0` = guessing, `1` = perfect). |
| **Bootstrap 95% CI** | Resampled confidence interval showing true pass-rate uncertainty. |
| **Prompt Injection** | Untrusted input trying to override system instructions; **indirect** = hidden in tool/RAG output. |
| **ASR / FPR** | Attack Success Rate (lower = safer) / False Positive Rate on benign inputs (lower = fewer false alarms). |
| **Outbox Pattern / DLQ** | Saves events inside the same DB transaction; retries later and isolates poison events in Dead-Letter Queue. |
| **RLS (Row-Level Security)** | PostgreSQL rule ensuring Tenant A can never read Tenant B's rows even if a `WHERE` clause is missed. |

---

## Honest Limitations
- Free-tier shadow pricing tracks list-price equivalent micro-dollars while invoice spend on Gemini/Groq free keys is `$0`.
- Default offline CI/tests use `mock`/`replay` providers (so Mock judge κ = `1.0`); live Gemini/Groq judge κ will naturally be lower due to remote LLM variance.
- Local vector store uses deterministic n-gram cosine embeddings (no external downloads); optional `faiss-cpu` and `presidio` extras are supported via `pyproject.toml`.
- `EVIDENCE.md`, `BUILDLOG.md`, `docs/REPORT.md`, and `docs/VIVA_CHEATSHEET.md` hold full proof outputs and interview prep.
