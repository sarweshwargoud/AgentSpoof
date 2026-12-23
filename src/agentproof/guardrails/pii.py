# ==========================================================
# FILE: src/agentproof/guardrails/pii.py
# PURPOSE: Layer B — PII detection & redaction (optional Presidio + Aadhaar/PAN/phone/email)
# PART OF FLOW: Step 4 of 6 (runs BEFORE Layer C LLM classifier so PII never leaves!)
# CALLED BY: guardrails/pipeline.py, api/routes/guardrails.py
# CALLS: re (and optional presidio_analyzer / presidio_anonymizer if installed)
# ==========================================================

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class PIIResult:
    # WHAT: Output of Layer B PII scanning and redaction.
    # WHY: [SECURITY] Free-tier LLM APIs may log prompts; redacting PII locally keeps users safe.
    action: str  # "allow" | "redact"
    redacted_text: str
    entities_found: list[str] = field(default_factory=list)
    backend: str = "custom_india_patterns"


# ---- SECTION: Custom Indian & Global PII Patterns ----
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AADHAAR", re.compile(r"\b[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}\b")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+91[\s-]?|91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")),
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
]


def _try_presidio_redact(text: str) -> tuple[str, list[str]] | None:
    # WHAT: Uses Microsoft Presidio if installed in the environment.
    # WHY: Seamless pluggable upgrade (`pip install agentproof[pii]`) with zero hard dependency.
    try:
        from presidio_analyzer import AnalyzerEngine  # type: ignore[import-not-found]
        from presidio_anonymizer import AnonymizerEngine  # type: ignore[import-not-found]
    except ImportError:
        return None

    analyzer = AnalyzerEngine()
    results = analyzer.analyze(text=text, language="en")
    if not results:
        return text, []
    anonymizer = AnonymizerEngine()
    anon = anonymizer.anonymize(text=text, analyzer_results=results)
    entities = sorted({r.entity_type for r in results})
    return anon.text, entities


def detect_and_redact_pii(text: str, use_presidio: bool = True) -> PIIResult:
    # WHAT: Detects and redacts Aadhaar, PAN, Indian phone, email (+ optional Presidio entities).
    # WHY: [SECURITY] Always runs locally BEFORE Layer C LLM classifier, DB storage, or logs.
    # INPUT -> OUTPUT: "Call +91 9876543210" -> PIIResult("redact", "Call [REDACTED_PHONE]", ["PHONE"]).
    if not text:
        return PIIResult(action="allow", redacted_text=text)

    cleaned = text
    found: list[str] = []
    backend = "custom_india_patterns"

    # Step 1: Always run deterministic Indian/global regexes (fast, high precision).
    for entity, pattern in _PATTERNS:
        if pattern.search(cleaned):
            cleaned = pattern.sub(f"[REDACTED_{entity}]", cleaned)
            found.append(entity)

    # Step 2: Optionally augment with Microsoft Presidio if installed.
    if use_presidio:
        presidio_out = _try_presidio_redact(cleaned)
        if presidio_out is not None:
            cleaned, p_entities = presidio_out
            found.extend(p_entities)
            backend = "custom+presidio"

    unique_entities = sorted(set(found))
    return PIIResult(
        action="redact" if unique_entities else "allow",
        redacted_text=cleaned,
        entities_found=unique_entities,
        backend=backend,
    )
