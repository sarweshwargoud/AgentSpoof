# ==========================================================
# FILE: src/agentproof/logging.py
# PURPOSE: Structured JSON logger with trace_id context and PII/secret scrubber
# PART OF FLOW: Step 2 of 6 (observability + security across every layer)
# CALLED BY: api/main.py, services, workers, providers
# CALLS: contextvars, json, logging, re
# ==========================================================

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

# ---- SECTION: Request Trace Context ----
# ContextVar = thread-safe & async-safe per-request variable (works with FastAPI concurrency).
# Every log line emitted inside a request automatically carries the same trace_id!
trace_id_var: ContextVar[str] = ContextVar("trace_id", default="-")
tenant_id_var: ContextVar[str] = ContextVar("tenant_id", default="-")

# ---- SECTION: Lightweight PII & Secret Scrubbers (India + Global) ----
# [SECURITY] Never allow raw Aadhaar, PAN, Indian phone, email, or API keys in logs or traces.
# (Phase 4 adds full Presidio + policy reporting; this baseline scrubber protects logs everywhere.)
_PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # API keys (Gemini AIza..., Groq gsk_..., AgentProof ap_..., Bearer tokens)
    ("SECRET_KEY", re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,}|gsk_[0-9A-Za-z]{20,}|ap_[a-z]+_[0-9A-Za-z_\-]{8,})\b")),
    ("BEARER_TOKEN", re.compile(r"(?i)(Bearer\s+)[0-9A-Za-z\-._~+/]+=*")),
    # Indian Aadhaar: 12 digits optionally grouped 4-4-4 (never starts with 0 or 1)
    ("AADHAAR", re.compile(r"\b[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}\b")),
    # Indian PAN card: 5 uppercase letters + 4 digits + 1 uppercase letter (e.g. ABCDE1234F)
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    # Indian mobile number: optional +91/91/0 prefix + 10 digits starting 6-9
    ("PHONE", re.compile(r"(?<!\d)(?:\+91[\s-]?|91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")),
    # Email address
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
]


def scrub_pii_and_secrets(text: str) -> tuple[str, list[str]]:
    # WHAT: Redacts secrets and common Indian/global PII patterns from a string.
    # WHY: [SECURITY] Logs and stored traces are often shared during debugging—redacting
    #      early ensures a customer's Aadhaar or Groq key can never leak accidentally.
    # INPUT -> OUTPUT: "My Aadhaar is 2345 6789 0123" -> ("My Aadhaar is [REDACTED_AADHAAR]", ["AADHAAR"]).
    # Step 1: Return early on empty text.
    if not text:
        return text, []

    cleaned = text
    hits: list[str] = []

    # Step 2: Apply each compiled regex in priority order (secrets before generic numbers).
    for label, pattern in _PII_PATTERNS:
        if label == "BEARER_TOKEN":
            if pattern.search(cleaned):
                cleaned = pattern.sub(r"\1[REDACTED_TOKEN]", cleaned)
                hits.append(label)
        else:
            if pattern.search(cleaned):
                cleaned = pattern.sub(f"[REDACTED_{label}]", cleaned)
                hits.append(label)

    return cleaned, hits


# ---- SECTION: Structured JSON Formatter ----
class JsonLogFormatter(logging.Formatter):
    # WHAT: Formats Python log records as single-line JSON with trace_id & scrubbed text.
    # WHY: Cloud log tools (Grafana Loki, Datadog, CloudWatch) index JSON fields cleanly.
    # INPUT -> OUTPUT: logging.LogRecord -> '{"ts":"...","level":"INFO","trace_id":"...","msg":"..."}'.
    def format(self, record: logging.LogRecord) -> str:
        raw_message = record.getMessage()
        safe_message, _ = scrub_pii_and_secrets(raw_message)

        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "trace_id": getattr(record, "trace_id", None) or trace_id_var.get(),
            "tenant_id": getattr(record, "tenant_id", None) or tenant_id_var.get(),
            "msg": safe_message,
        }

        # Attach optional structured fields passed via `logger.info(..., extra={"fields": {...}})`
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            safe_fields: dict[str, Any] = {}
            for key, value in extra_fields.items():
                if isinstance(value, str):
                    safe_val, _ = scrub_pii_and_secrets(value)
                    safe_fields[key] = safe_val
                else:
                    safe_fields[key] = value
            payload["fields"] = safe_fields

        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            safe_exc, _ = scrub_pii_and_secrets(exc_text)
            payload["exc"] = safe_exc

        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    # WHAT: Configures root logger to emit structured JSON to stdout.
    # WHY: Docker containers capture stdout cleanly; avoiding duplicate handlers keeps logs crisp.
    # INPUT -> OUTPUT: "INFO" -> configured root logger.
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not any(isinstance(getattr(h, "formatter", None), JsonLogFormatter) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        root.handlers.clear()
        root.addHandler(handler)


def get_logger(name: str) -> logging.Logger:
    # WHAT: Returns a named module logger.
    # WHY: Keeps log filtering simple (e.g. `agentproof.services.traces`).
    # INPUT -> OUTPUT: __name__ -> logging.Logger.
    return logging.getLogger(name)
