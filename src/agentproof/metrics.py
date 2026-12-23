# ==========================================================
# FILE: src/agentproof/metrics.py
# PURPOSE: Prometheus counters & histograms exported at GET /metrics
# PART OF FLOW: Step 2 of 6 (observability & SLA tracking)
# CALLED BY: api/main.py, services/traces.py, cost/budget.py
# CALLS: prometheus_client
# ==========================================================

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

# ---- SECTION: HTTP Gateway Metrics ----
# Counter = number that only goes up (total requests, total errors).
# Histogram = buckets of durations so Prometheus can compute p50/p95/p99 latency.
HTTP_REQUESTS_TOTAL = Counter(
    "agentproof_http_requests_total",
    "Total HTTP requests handled by AgentProof gateway",
    ["method", "path", "status"],
)

HTTP_REQUEST_LATENCY_SECONDS = Histogram(
    "agentproof_http_request_latency_seconds",
    "HTTP request processing duration in seconds",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

# ---- SECTION: Trace Ingestion & Idempotency Metrics ----
TRACES_INGESTED_TOTAL = Counter(
    "agentproof_traces_ingested_total",
    "New unique traces stored",
    ["tenant_id"],
)

TRACES_DEDUPLICATED_TOTAL = Counter(
    "agentproof_traces_deduplicated_total",
    "Idempotent trace retries mirrored without inserting duplicates",
    ["tenant_id"],
)

TRACES_CONFLICT_TOTAL = Counter(
    "agentproof_traces_conflict_total",
    "Trace ingestion conflicts (same trace_id, different payload -> 409)",
    ["tenant_id"],
)

# ---- SECTION: Cost & Budget Metrics ----
COST_MICROUSD_TOTAL = Counter(
    "agentproof_cost_microusd_total",
    "Cumulative shadow/billed micro-dollars recorded in cost_ledger",
    ["tenant_id", "source"],
)

BUDGET_BLOCKS_TOTAL = Counter(
    "agentproof_budget_blocks_total",
    "Requests blocked by tenant budget (402) or concurrency cap (429)",
    ["tenant_id", "status_code"],
)

GUARDRAIL_EVENTS_TOTAL = Counter(
    "agentproof_guardrail_events_total",
    "Guardrail policy decisions by layer and action",
    ["layer", "action"],
)


def render_metrics() -> tuple[bytes, str]:
    # WHAT: Serializes all registered Prometheus metrics into exposition text format.
    # WHY: Scraped periodically by Prometheus/Grafana to power live alerts & charts.
    # INPUT -> OUTPUT: () -> (bytes_body, content_type_header).
    return generate_latest(), CONTENT_TYPE_LATEST
