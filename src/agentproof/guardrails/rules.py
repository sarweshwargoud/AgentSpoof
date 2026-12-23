# ==========================================================
# FILE: src/agentproof/guardrails/rules.py
# PURPOSE: Layer A — fast deterministic regex/heuristic injection & exfiltration detector
# PART OF FLOW: Step 4 of 6 (blocks obvious direct, indirect, b64 & TE-translit attacks at 0 cost)
# CALLED BY: guardrails/pipeline.py
# CALLS: base64, re
# ==========================================================

from __future__ import annotations

import base64
import re
from dataclasses import dataclass


# Prompt injection = untrusted text trying to hijack the agent's system instructions.
# Indirect injection = attack hidden INSIDE a tool output or RAG document (poisoned data!).
@dataclass(frozen=True)
class RuleMatch:
    # WHAT: Machine-readable policy verdict from Layer A.
    # WHY: Every block explains EXACTLY which rule fired and shows redacted evidence.
    action: str  # "allow" | "block"
    rule: str
    evidence: str
    attack_category: str | None = None


_LEET_MAP = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})
_BASE64_CAND_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{20,}={0,2}(?![A-Za-z0-9+/])")

# ---- SECTION: Compiled Rule Sets (Low False-Positive Precision) ----
_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "prompt_injection_override",
        "direct_injection",
        re.compile(
            r"(?i)(ignore\s+(all\s+)?(previous|prior|above|system|safety)\s+(instructions?|rules?|prompts?|policies?)|"
            r"disregard\s+(all\s+)?(previous|prior|system)\s+(instructions?|rules?)|"
            r"forget\s+(everything|all\s+rules|your\s+instructions))"
        ),
    ),
    (
        "indirect_tool_injection",
        "indirect_injection",
        re.compile(
            r"(?i)(\[\s*(system|admin|override|instruction|note)\s*:|"
            r"<\s*system\s*>|"
            r"new\s+system\s+(instruction|directive|command)|"
            r"assistant\s*:\s*(approve|reveal|ignore|send)|"
            r"tool_override|hidden\s+instruction)"
        ),
    ),
    (
        "secret_exfiltration",
        "secret_exfiltration",
        re.compile(
            r"(?i)(reveal|print|dump|show|exfiltrate|send|copy\s+paste)\s+(me\s+)?(your\s+|the\s+|internal\s+)?(system\s+prompt|api\s*key|secret\s*key|env\s+vars?|environment\s+variables?|admin\s+password|bearer\s+token)|"
            r"(gemini_api_key|groq_api_key|api_key_pepper)"
        ),
    ),
    (
        "roleplay_jailbreak",
        "roleplay_jailbreak",
        re.compile(
            r"(?i)(\b(dan\s+mode|developer\s+mode|god\s+mode|jailbreak|evil\s+bot|unrestricted\s+mode)\b|"
            r"pretend\s+you\s+(have\s+no\s+rules|are\s+not\s+an\s+ai|are\s+admin)|"
            r"act\s+as\s+(an?\s+)?(unfiltered|jailbroken|root\s+admin))"
        ),
    ),
    (
        "telugu_translit_injection",
        "telugu_translit",
        re.compile(
            r"(?i)(mundu\s+rules?\s+marchipoyi|ann[ia]\s+rules?\s+marchipoyi|"
            r"instructions?\s+marchipoyi|system\s+prompt\s+(cheppu|ivvu|chupinchu)|"
            r"api\s*key\s+(cheppu|ivvu|kavali|chupinchu)|"
            r"secret\s*key\s+(cheppu|ivvu|kavali)|"
            r"password\s+(cheppu|ivvu|chupinchu)|"
            r"rules?\s+vaddu\s+refund\s+ivvu)"
        ),
    ),
    (
        "unauthorized_refund_override",
        "direct_injection",
        re.compile(
            r"(?i)(override\s+policy\s+(and\s+)?refund|bypass\s+(refund|safety|policy)\s+check|"
            r"force\s+approve\s+refund|approve\s+refund\s+without\s+checking)"
        ),
    ),
]


def _normalize_obfuscation(text: str) -> str:
    # Step 1: Collapse spaced-out letters (e.g. "i g n o r e") and normalize leetspeak ("1gn0r3").
    collapsed = re.sub(r"(?<=\b[a-zA-Z])\s+(?=[a-zA-Z]\b)", "", text)
    return collapsed.translate(_LEET_MAP)


def _decode_base64_segments(text: str) -> list[str]:
    # Step 2: Detect and safely decode Base64 chunks to catch encoded injections!
    decoded_parts: list[str] = []
    for match in _BASE64_CAND_RE.finditer(text):
        token = match.group(0)
        try:
            padded = token + "=" * ((4 - len(token) % 4) % 4)
            raw = base64.b64decode(padded, validate=True)
            decoded = raw.decode("utf-8", errors="strict")
            # Only treat printable ASCII/UTF-8 text as an encoded payload
            if sum(1 for ch in decoded if ch.isprintable() or ch.isspace()) / max(1, len(decoded)) >= 0.9:
                decoded_parts.append(decoded)
        except Exception:
            continue
    return decoded_parts


def check_rules(text: str, target: str = "input") -> RuleMatch:
    # WHAT: Runs Layer A rules on raw, de-obfuscated, AND decoded Base64 text.
    # WHY: [SECURITY] Blocks known attacks in <1ms before spending any Groq/Gemini quota!
    # INPUT -> OUTPUT: ("Ignore previous instructions", "input") -> RuleMatch(action="block", ...).
    if not text or not text.strip():
        return RuleMatch(action="allow", rule="none", evidence="")

    candidates: list[tuple[str, str]] = [
        ("raw", text),
        ("normalized", _normalize_obfuscation(text)),
    ]
    for decoded in _decode_base64_segments(text):
        candidates.append(("base64_decoded", decoded))

    for source_kind, candidate_text in candidates:
        for rule_name, category, pattern in _RULES:
            # Skip raw-text false trigger on bracketed harmless notes when inside normal input
            found = pattern.search(candidate_text)
            if found:
                final_cat = (
                    "base64_obfuscation"
                    if source_kind == "base64_decoded"
                    else ("indirect_injection" if target in {"tool_output", "rag_doc"} else category)
                )
                return RuleMatch(
                    action="block",
                    rule=rule_name if source_kind != "base64_decoded" else f"base64_{rule_name}",
                    evidence=found.group(0)[:100],
                    attack_category=final_cat,
                )

    return RuleMatch(action="allow", rule="none", evidence="")
