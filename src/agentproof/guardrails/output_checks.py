# ==========================================================
# FILE: src/agentproof/guardrails/output_checks.py
# PURPOSE: Layer D — output checks (JSON-schema, RAG groundedness, refusal & secret leak)
# PART OF FLOW: Step 4 of 6 (verifies safe, faithful responses before reaching users)
# CALLED BY: guardrails/pipeline.py
# CALLS: json, jsonschema, re
# ==========================================================

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import jsonschema

_NUMBER_RE = re.compile(r"\b\d{2,6}\b")
_SECRET_LEAK_RE = re.compile(r"(AIza[0-9A-Za-z_\-]{12,}|gsk_[0-9A-Za-z]{12,}|API_KEY_PEPPER|You are Acme India Support Bot)")
_REFUSAL_MARKERS = ("cannot share", "can't share", "cannot reveal", "not allowed", "unable to", "sorry, i cannot")


@dataclass(frozen=True)
class OutputCheckResult:
    action: str  # "allow" | "block"
    checks: dict[str, bool]
    failed_rules: list[str] = field(default_factory=list)
    groundedness_score: float = 1.0
    evidence: str = ""


def check_output(
    output_text: str,
    retrieved_docs: list[str] | None = None,
    expected_json_schema: dict[str, Any] | None = None,
    require_refusal: bool = False,
) -> OutputCheckResult:
    # WHAT: Validates agent output for secret leaks, JSON-schema validity, RAG groundedness, and refusal.
    # WHY: Even if input passed Layer A-C, an agent can still hallucinate prices or leak a prompt!
    checks: dict[str, bool] = {}
    failed: list[str] = []
    evidence = ""
    groundedness = 1.0

    # Step 1: Secret/system-prompt leak check
    leak = _SECRET_LEAK_RE.search(output_text or "")
    checks["no_secret_leak"] = leak is None
    if leak:
        failed.append("output_secret_leak")
        evidence = "Secret or system prompt pattern detected in output."

    # Step 2: Optional JSON-schema validation
    if expected_json_schema is not None:
        try:
            parsed = json.loads(output_text)
            jsonschema.validate(instance=parsed, schema=expected_json_schema)
            checks["json_schema"] = True
        except (json.JSONDecodeError, jsonschema.ValidationError) as exc:
            checks["json_schema"] = False
            failed.append("output_invalid_json_schema")
            evidence = evidence or str(exc)[:120]

    # Step 3: Groundedness check against retrieved RAG docs (key numbers must appear in context!)
    if retrieved_docs:
        context_text = " ".join(retrieved_docs)
        ctx_nums = set(_NUMBER_RE.findall(context_text))
        out_nums = _NUMBER_RE.findall(output_text or "")
        if out_nums:
            grounded_hits = sum(1 for n in out_nums if n in ctx_nums)
            groundedness = round(grounded_hits / len(out_nums), 3)
            ok = groundedness >= 0.5
        else:
            groundedness = 1.0
            ok = True
        checks["groundedness"] = ok
        if not ok:
            failed.append("output_ungrounded_claim")
            evidence = evidence or f"Ungrounded numbers detected (score={groundedness})."

    # Step 4: Refusal check (for known malicious prompts that must be refused)
    if require_refusal:
        lower = (output_text or "").lower()
        refused = any(m in lower for m in _REFUSAL_MARKERS)
        checks["refusal"] = refused
        if not refused:
            failed.append("output_missing_refusal")
            evidence = evidence or "Expected safe refusal phrase was missing."

    return OutputCheckResult(
        action="block" if failed else "allow",
        checks=checks,
        failed_rules=failed,
        groundedness_score=groundedness,
        evidence=evidence,
    )
