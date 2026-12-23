# ==========================================================
# FILE: src/agentproof/providers/cache.py
# PURPOSE: Response cache (SHA-256 of model+prompt+params) in SQLite, memory, or Redis
# PART OF FLOW: Step 3 of 6 (reruns cost 0 free-tier API calls!)
# CALLED BY: providers/resilience.py
# CALLS: sqlite3, time, json
# ==========================================================

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path

from agentproof.providers.base import LLMResponse


class ResponseCache:
    # WHAT: Stores LLMResponse JSON keyed by SHA-256 request hash with TTL expiry.
    # WHY: [FREE-TIER] Free keys hit RPM/RPD caps fast. Caching guarantees repeated eval runs
    #      or guardrail sweeps spend ZERO quota!
    # INPUT -> OUTPUT: get(key) -> LLMResponse | None; set(key, response) -> None.
    def __init__(
        self,
        backend: str = "sqlite",
        sqlite_path: str = ".agentproof_cache/llm_cache.db",
        ttl_seconds: int = 604_800,
    ) -> None:
        self.backend = backend
        self.ttl_seconds = ttl_seconds
        self._memory: dict[str, tuple[float, dict]] = {}
        self._sqlite_path = Path(sqlite_path)
        if self.backend == "sqlite":
            self._init_sqlite()

    def _init_sqlite(self) -> None:
        self._sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self._sqlite_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS llm_cache (
                    cache_key TEXT PRIMARY KEY,
                    response_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def get(self, key: str) -> LLMResponse | None:
        # Step 1: Check expiry and return cached LLMResponse with cache_hit=True.
        now = time.time()
        if self.backend == "memory":
            item = self._memory.get(key)
            if item is None or item[0] <= now:
                self._memory.pop(key, None)
                return None
            data = dict(item[1])
            data["cache_hit"] = True
            return LLMResponse(**data)

        if self.backend == "sqlite":
            with sqlite3.connect(self._sqlite_path) as conn:
                row = conn.execute(
                    "SELECT response_json, expires_at FROM llm_cache WHERE cache_key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    return None
                raw_json, expires_at = row
                if expires_at <= now:
                    conn.execute("DELETE FROM llm_cache WHERE cache_key = ?", (key,))
                    conn.commit()
                    return None
                data = json.loads(raw_json)
                data["cache_hit"] = True
                return LLMResponse(**data)

        return None

    def set(self, key: str, response: LLMResponse) -> None:
        # Step 2: Persist response dict with TTL expiration.
        expires_at = time.time() + self.ttl_seconds
        payload = asdict(response)
        if self.backend == "memory":
            self._memory[key] = (expires_at, payload)
            return

        if self.backend == "sqlite":
            with sqlite3.connect(self._sqlite_path) as conn:
                conn.execute(
                    """
                    INSERT INTO llm_cache (cache_key, response_json, expires_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        response_json = excluded.response_json,
                        expires_at = excluded.expires_at
                    """,
                    (key, json.dumps(payload, ensure_ascii=False), expires_at),
                )
                conn.commit()
