# ==========================================================
# FILE: src/agentproof/providers/limiter.py
# PURPOSE: Per-provider async token-bucket rate limiter (RPM & TPM)
# PART OF FLOW: Step 3 of 6 (prevents HTTP 429 storms on free tiers)
# CALLED BY: providers/resilience.py
# CALLS: asyncio, time
# ==========================================================

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable


# Token bucket = rate limiter holding up to `capacity` tokens and refilling steadily
# over time. Think of a water tank filling at a steady trickle: bursts can drain stored
# water quickly, then callers wait smoothly for the tank to refill instead of crashing!
class TokenBucketLimiter:
    # WHAT: Dual-bucket async limiter enforcing BOTH Requests/Min (RPM) and Tokens/Min (TPM).
    # WHY: [FREE-TIER] Groq & Gemini reject calls if EITHER RPM OR TPM is exceeded.
    # INPUT -> OUTPUT: await acquire(estimated_tokens) -> waits if needed, returns wait_seconds.
    def __init__(
        self,
        rpm: int,
        tpm: int,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], asyncio.Future] | None = None,
    ) -> None:
        self.rpm_capacity = float(rpm)
        self.rpm_refill_per_sec = float(rpm) / 60.0
        self.tpm_capacity = float(tpm)
        self.tpm_refill_per_sec = float(tpm) / 60.0
        self._clock = clock
        self._sleep = sleep_fn or asyncio.sleep

        self._req_tokens = self.rpm_capacity
        self._tok_tokens = self.tpm_capacity
        self._last_refill = self._clock()
        self._lock = asyncio.Lock()

    def _refill(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_refill)
        if elapsed > 0:
            self._req_tokens = min(
                self.rpm_capacity, self._req_tokens + elapsed * self.rpm_refill_per_sec
            )
            self._tok_tokens = min(
                self.tpm_capacity, self._tok_tokens + elapsed * self.tpm_refill_per_sec
            )
            self._last_refill = now

    async def acquire(self, estimated_tokens: int = 100) -> float:
        # Step 1: Cap single-request estimate at bucket capacity so oversized prompts can't deadlock.
        needed_tokens = float(min(max(1, estimated_tokens), int(self.tpm_capacity)))
        total_waited = 0.0

        while True:
            async with self._lock:
                now = self._clock()
                self._refill(now)

                # Step 2: Check whether BOTH RPM and TPM buckets have room.
                if self._req_tokens >= 1.0 and self._tok_tokens >= needed_tokens:
                    self._req_tokens -= 1.0
                    self._tok_tokens -= needed_tokens
                    return total_waited

                # Step 3: Compute exact wait until both buckets refill enough.
                wait_req = (
                    (1.0 - self._req_tokens) / self.rpm_refill_per_sec
                    if self._req_tokens < 1.0
                    else 0.0
                )
                wait_tok = (
                    (needed_tokens - self._tok_tokens) / self.tpm_refill_per_sec
                    if self._tok_tokens < needed_tokens
                    else 0.0
                )
                wait_for = max(wait_req, wait_tok, 0.01)

            await self._sleep(wait_for)
            total_waited += wait_for
