# BUILDLOG — Honest Engineering & AI Usage Log

This log records where AI assistance helped, where it made mistakes or needed correction, and what engineering decisions changed along the way.

---

## Phase 1 — Design + Schema
- **What AI helped with:**
  - Drafted layered architecture, cross-dialect SQLAlchemy 2.0 ORM models, Alembic migration with PostgreSQL RLS policies, pinned `pricing.yaml` / `providers.yaml` / `gate.yaml`, and the Phase 1 design doc.
- **Mistakes / adjustments caught early:**
  - *Cross-dialect RLS:* Initial instinct was to put Postgres-specific `ENABLE ROW LEVEL SECURITY` unconditionally in migration `0001`. Caught that local SQLite unit tests would fail on that DDL, so guarded RLS SQL behind `if bind.dialect.name == "postgresql":` while keeping app-layer `tenant_id` scoping active on every dialect.
  - *Free-tier billing illusion:* Free-tier Gemini and Groq keys invoice `$0`, which would make budget guards and router charts meaningless if we stored literal zeros. Switched to documented **shadow list-price micro-dollars** in `config/pricing.yaml` while explicitly tagging `is_free_tier_shadow: true`.
  - *Free-tier privacy risk:* Realized running Layer C (Groq 8b LLM classifier) before Layer B (PII redaction) would leak Aadhaar/PAN/phone numbers to a free external API. Ordered Layer B strictly before Layer C in `docs/DESIGN.md`.
- **Verification:** Checked via `pytest tests/unit/test_phase1_config_and_schema.py` (see output in Phase 1 summary).
