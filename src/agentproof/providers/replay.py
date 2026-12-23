# ==========================================================
# FILE: src/agentproof/providers/replay.py
# PURPOSE: Cassette recorder & deterministic replayer for zero-key CI and tests
# PART OF FLOW: Step 3 of 6 (reproducible replay mode!)
# CALLED BY: providers/resilience.py
# CALLS: json, pathlib
# ==========================================================

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from agentproof.providers.base import LLMResponse


class CassetteStore:
    # WHAT: Saves and loads recorded LLM responses in a versioned JSON cassette file.
    # WHY: [FREE-TIER] PR CI runs in replay mode with ZERO API keys and 100% determinism.
    # INPUT -> OUTPUT: get(key) -> LLMResponse(replayed=True) | None; record(key, resp) -> saves JSON.
    def __init__(self, cassette_path: Path) -> None:
        self.path = cassette_path
        self._entries: dict[str, dict] = {}
        if self.path.exists():
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._entries = raw

    def get(self, key: str) -> LLMResponse | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        data = dict(entry)
        data["replayed"] = True
        return LLMResponse(**data)

    def record(self, key: str, response: LLMResponse) -> None:
        self._entries[key] = asdict(response)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self._entries, indent=2, sort_keys=True, ensure_ascii=False),
            encoding="utf-8",
        )
