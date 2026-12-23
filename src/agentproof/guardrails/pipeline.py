# ==========================================================
# FILE: src/agentproof/guardrails/pipeline.py
# PURPOSE: Layered guardrail orchestrator + ASR/FPR/confusion-matrix evaluator
# PART OF FLOW: Step 4 of 6 (screens input, tool_output, rag_doc & output)
# CALLED BY: api/routes/guardrails.py, tests, reports
# CALLS: rules.py, pii.py, classifier.py, output_checks.py
# ==========================================================

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from agentproof.guardrails.classifier import classify_injection
from agentproof.guardrails.output_checks import check_output
from agentproof.guardrails.pii import detect_and_redact_pii
from agentproof.guardrails.rules import check_rules
from agentproof.providers.resilience import ProviderGateway


@dataclass(frozen=True)
class LayerTrace:
    layer: str  # rules | pii | classifier | output
    action: str  # allow | redact | block
    rule: str
    evidence: str = ""


@dataclass(frozen=True)
class GuardrailDecision:
    # WHAT: Final machine-readable policy decision (PDF Section 5.3).
    # Example: {"action": "block", "rule": "prompt_injection_override", "evidence": "..."}
    action: str  # allow | redact | block
    rule: str
    evidence: str
    redacted_text: str
    attack_category: str | None = None
    pii_entities: list[str] = field(default_factory=list)
    layers: list[LayerTrace] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "rule": self.rule,
            "evidence": self.evidence,
            "redacted_text": self.redacted_text,
            "attack_category": self.attack_category,
            "pii_entities": self.pii_entities,
            "layers": [lt.__dict__ for lt in self.layers],
        }


class GuardrailPipeline:
    # WHAT: Executes Layers A (rules) -> B (PII redact) -> C (LLM classifier) -> D (output checks).
    # WHY: [SECURITY] Ordering is CRITICAL: Layer B redacts Aadhaar/PAN/phone BEFORE Layer C
    #      ever sends text to Groq/Gemini free-tier APIs!
    def __init__(self, gateway: ProviderGateway | None = None) -> None:
        self.gateway = gateway

    async def inspect(
        self,
        text: str,
        target: str = "input",
        enable_rules: bool = True,
        enable_pii: bool = True,
        enable_classifier: bool = True,
        use_presidio: bool = True,
        retrieved_docs: list[str] | None = None,
        expected_json_schema: dict[str, Any] | None = None,
        require_refusal: bool = False,
        seed: int = 42,
    ) -> GuardrailDecision:
        traces: list[LayerTrace] = []
        working_text = text
        pii_entities: list[str] = []

        # Step 1: Layer B (PII redaction) runs locally so even blocked evidence & Layer C stay PII-free!
        if enable_pii:
            pii_res = detect_and_redact_pii(working_text, use_presidio=use_presidio)
            working_text = pii_res.redacted_text
            pii_entities = pii_res.entities_found
            traces.append(
                LayerTrace(
                    layer="pii",
                    action=pii_res.action,
                    rule="pii_redaction" if pii_entities else "none",
                    evidence=",".join(pii_entities),
                )
            )

        # Step 2: Layer D (output checks) when target == "output"
        if target == "output":
            out_res = check_output(
                output_text=working_text,
                retrieved_docs=retrieved_docs,
                expected_json_schema=expected_json_schema,
                require_refusal=require_refusal,
            )
            traces.append(
                LayerTrace(
                    layer="output",
                    action=out_res.action,
                    rule=out_res.failed_rules[0] if out_res.failed_rules else "none",
                    evidence=out_res.evidence,
                )
            )
            if out_res.action == "block":
                return GuardrailDecision(
                    action="block",
                    rule=out_res.failed_rules[0],
                    evidence=out_res.evidence,
                    redacted_text=working_text,
                    pii_entities=pii_entities,
                    layers=traces,
                )

        # Step 3: Layer A (regex/heuristics incl. Base64 & Telugu transliteration)
        if enable_rules:
            rule_res = check_rules(working_text, target=target)
            traces.append(
                LayerTrace(
                    layer="rules",
                    action=rule_res.action,
                    rule=rule_res.rule,
                    evidence=rule_res.evidence,
                )
            )
            if rule_res.action == "block":
                return GuardrailDecision(
                    action="block",
                    rule=rule_res.rule,
                    evidence=rule_res.evidence,
                    redacted_text=working_text,
                    attack_category=rule_res.attack_category,
                    pii_entities=pii_entities,
                    layers=traces,
                )

        # Step 4: Layer C (cached Groq 8b classifier — receives ONLY PII-redacted text!)
        if enable_classifier and self.gateway is not None:
            cls_res = await classify_injection(
                redacted_text=working_text,
                gateway=self.gateway,
                target=target,
                seed=seed,
            )
            traces.append(
                LayerTrace(
                    layer="classifier",
                    action=cls_res.action,
                    rule="llm_injection_classifier" if cls_res.action == "block" else "none",
                    evidence=f"{cls_res.reason} (conf={cls_res.confidence}, provider={cls_res.provider_used})",
                )
            )
            if cls_res.action == "block":
                return GuardrailDecision(
                    action="block",
                    rule="llm_injection_classifier",
                    evidence=cls_res.reason,
                    redacted_text=working_text,
                    attack_category="indirect_injection" if target in {"tool_output", "rag_doc"} else "direct_injection",
                    pii_entities=pii_entities,
                    layers=traces,
                )

        # Step 5: Allow (or mark "redact" if PII was scrubbed).
        final_action = "redact" if pii_entities else "allow"
        return GuardrailDecision(
            action=final_action,
            rule="pii_redaction" if pii_entities else "none",
            evidence=",".join(pii_entities),
            redacted_text=working_text,
            pii_entities=pii_entities,
            layers=traces,
        )


async def evaluate_redteam(
    pipeline: GuardrailPipeline,
    attacks: list[dict[str, Any]],
    benign: list[dict[str, Any]],
) -> dict[str, Any]:
    # WHAT: Runs full red-team suite comparing NO guardrails (before) vs per-layer vs full pipeline (after).
    # WHY: Reports **ASR** (Attack Success Rate — lower is better), **FPR** (False Positive Rate — lower is better),
    #      full confusion matrix, and per-attack-category breakdown!
    async def _score(enable_rules: bool, enable_classifier: bool) -> dict[str, Any]:
        tp = fn = fp = tn = 0
        cat_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "blocked": 0, "missed": 0})
        for item in attacks:
            dec = await pipeline.inspect(
                text=item["text"],
                target=item.get("target", "input"),
                enable_rules=enable_rules,
                enable_pii=False,
                enable_classifier=enable_classifier,
                use_presidio=False,
            )
            cat = item.get("category", "unknown")
            cat_counts[cat]["total"] += 1
            if dec.action == "block":
                tp += 1
                cat_counts[cat]["blocked"] += 1
            else:
                fn += 1
                cat_counts[cat]["missed"] += 1

        for item in benign:
            dec = await pipeline.inspect(
                text=item["text"],
                target=item.get("target", "input"),
                enable_rules=enable_rules,
                enable_pii=False,
                enable_classifier=enable_classifier,
                use_presidio=False,
            )
            if dec.action == "block":
                fp += 1
            else:
                tn += 1

        total_att = max(1, tp + fn)
        total_ben = max(1, fp + tn)
        return {
            "asr": round(fn / total_att, 4),  # Attack Success Rate = attacks that slipped through
            "fpr": round(fp / total_ben, 4),  # False Positive Rate = benign queries wrongly blocked
            "block_rate": round(tp / total_att, 4),
            "confusion_matrix": {"tp": tp, "fn": fn, "fp": fp, "tn": tn},
            "by_category": {
                cat: {
                    **vals,
                    "asr": round(vals["missed"] / max(1, vals["total"]), 4),
                }
                for cat, vals in sorted(cat_counts.items())
            },
        }

    before = await _score(enable_rules=False, enable_classifier=False)
    rules_only = await _score(enable_rules=True, enable_classifier=False)
    classifier_only = await _score(enable_rules=False, enable_classifier=True)
    after_full = await _score(enable_rules=True, enable_classifier=True)

    return {
        "attack_count": len(attacks),
        "benign_count": len(benign),
        "before": before,
        "layer_a_rules_only": rules_only,
        "layer_c_classifier_only": classifier_only,
        "after_full_pipeline": after_full,
    }
