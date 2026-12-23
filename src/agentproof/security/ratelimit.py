# ==========================================================
# FILE: src/agentproof/security/ratelimit.py
# PURPOSE: Per-tenant sliding-window API rate limiter (in-memory + Redis-ready)
# PART OF FLOW: Step 2 of 6 (noisy-neighbor & burst protection)
# CALLED BY: FastAPI routes / middleware
# CALLS: time, collections.deque
# ==========================================================

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque


class TenantRateLimiter:
    # WHAT: Sliding-window counter limiting HTTP requests per tenant per minute.
    # WHY: [SECURITY] Stops one runaway script or abusive tenant from crashing the API
    #      for everyone else (like UPI rate limits protecting bank servers on Diwali night).
    # INPUT -> OUTPUT: check(tenant_id) -> (allowed: bool, retry_after_seconds: int).
    def __init__(self, requests_per_minute: int = 3000, window_seconds: int = 60) -> None:
        self.requests_per_minute = requests_per_minute
        self.window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def check(self, tenant_id: str) -> tuple[bool, int]:
        # Step 1: Acquire async lock so concurrent requests cannot race past the cap.
        now = time.monotonic()
        cutoff = now - self.window_seconds
        async with self._lock:
            bucket = self._buckets[tenant_id]
            # Step 2: Drop timestamps older than the sliding window.
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            # Step 3: Reject if window is already full and compute Retry-After header.
            if len(bucket) >= self.requests_per_minute:
                oldest = bucket[0]
                retry_after = max(1, int(self.window_seconds - (now - oldest)) + 1)
                return False, retry_after
            # Step 4: Record current request timestamp and allow.
            bucket.append(now)
            return True, 0

    def reset(self) -> None:
        # [TEST] Clears all tenant windows between unit/integration tests.
        self._buckets.clear()
