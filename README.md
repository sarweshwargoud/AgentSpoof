# AgentProof — Eval, Guardrail & Cost Gateway for Production AI Agents

Built for Gemini and Groq free tiers with zero-key replay mode, integer micro-dollar cost control, multi-judge ensemble calibration, layered guardrails, async workers, CI regression gating, MCP server, and dashboard.

*(Full ASCII flow diagram, "Read the code in this order" guide, and glossary are finalized in Phase 6.)*

## Quick Start (Phase 1)
```bash
cp .env.example .env
alembic upgrade head
python scripts/seed.py
pytest tests/unit/test_phase1_config_and_schema.py
```

Or via Docker Compose:
```bash
docker compose up --build -d
```
