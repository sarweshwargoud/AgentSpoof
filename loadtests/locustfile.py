# ==========================================================
# FILE: loadtests/locustfile.py
# PURPOSE: Locust load test targeting 100+ req/s POST /traces with duplicate retries
# RUN: locust -f loadtests/locustfile.py --host http://localhost:8000 --headless -u 50 -r 25 -t 15s
# ==========================================================

from __future__ import annotations

import os
import random
import uuid

from locust import HttpUser, between, task

API_KEY = os.getenv("LOADTEST_API_KEY", "ap_operator_demo_key_change_me")


class TraceIngestUser(HttpUser):
    wait_time = between(0.01, 0.05)

    def on_start(self) -> None:
        self._recent_ids: list[str] = []

    @task(3)
    def ingest_unique_trace(self) -> None:
        tid = f"lt-{uuid.uuid4().hex[:14]}"
        self._recent_ids.append(tid)
        if len(self._recent_ids) > 50:
            self._recent_ids.pop(0)
        self.client.post(
            "/traces",
            headers={"X-API-Key": API_KEY},
            json=self._payload(tid),
            name="POST /traces (unique)",
        )

    @task(1)
    def retry_existing_trace(self) -> None:
        if not self._recent_ids:
            return
        tid = random.choice(self._recent_ids)
        self.client.post(
            "/traces",
            headers={"X-API-Key": API_KEY},
            json=self._payload(tid),
            name="POST /traces (duplicate retry)",
        )

    @staticmethod
    def _payload(trace_id: str) -> dict:
        return {
            "trace_id": trace_id,
            "agent_name": "support-bot-en-te",
            "language": "en",
            "status": "ok",
            "input_text": "Track order ORD-101",
            "output_text": "Order ORD-101 is shipped.",
            "spans": [
                {
                    "span_id": "sp-1",
                    "name": "llm_reply",
                    "span_type": "llm",
                    "provider": "mock",
                    "model": "mock/agentproof-mock-v1",
                    "input_tokens": 100,
                    "output_tokens": 25,
                    "latency_ms": 12,
                }
            ],
        }
