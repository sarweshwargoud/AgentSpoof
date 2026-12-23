# ==========================================================
# FILE: src/agentproof/dashboard/app.py
# PURPOSE: Auth-protected Streamlit dashboard for AgentProof metrics & reviews
# PART OF FLOW: Step 5 of 6 (visual UI over FastAPI /reports/dashboard/summary)
# RUN: streamlit run src/agentproof/dashboard/app.py
# ==========================================================

from __future__ import annotations

import hmac
import os

import httpx
import streamlit as st

# ---- SECTION: Configuration ----
API_BASE_URL = os.getenv("DASHBOARD_API_BASE_URL", "http://localhost:8000").rstrip("/")
EXPECTED_PASSWORD = os.getenv("DASHBOARD_LOGIN_PASSWORD", "demo-dashboard-pass-change-me")

st.set_page_config(page_title="AgentProof Dashboard", layout="wide")


def _require_login() -> str | None:
    # WHAT: Simple session-backed password + tenant API-key login gate.
    # WHY: [SECURITY] Dashboard is never left open without authentication!
    if "authenticated" not in st.session_state:
        st.session_state.authenticated = False
        st.session_state.api_key = ""

    if not st.session_state.authenticated:
        st.title("AgentProof — Sign In")
        with st.form("login_form"):
            pw = st.text_input("Dashboard Password", type="password")
            api_key = st.text_input("Tenant API Key (viewer+)", type="password")
            submitted = st.form_submit_button("Sign In")
        if submitted:
            if hmac.compare_digest(pw, EXPECTED_PASSWORD) and api_key.strip():
                st.session_state.authenticated = True
                st.session_state.api_key = api_key.strip()
                st.rerun()
            else:
                st.error("Invalid password or empty API key.")
        return None
    return st.session_state.api_key


def _fetch_summary(api_key: str) -> dict | None:
    try:
        resp = httpx.get(
            f"{API_BASE_URL}/reports/dashboard/summary",
            headers={"X-API-Key": api_key},
            timeout=10.0,
        )
        if resp.status_code != 200:
            st.error(f"Gateway returned HTTP {resp.status_code}: {resp.text[:200]}")
            return None
        return resp.json()
    except Exception as exc:
        st.error(f"Cannot reach AgentProof API at {API_BASE_URL}: {exc}")
        return None


def main() -> None:
    api_key = _require_login()
    if not api_key:
        return

    with st.sidebar:
        st.markdown("### AgentProof Control")
        if st.button("Refresh Data"):
            st.rerun()
        if st.button("Sign Out"):
            st.session_state.authenticated = False
            st.session_state.api_key = ""
            st.rerun()

    st.title("AgentProof — Eval, Guardrail & Cost Gateway")
    data = _fetch_summary(api_key)
    if data is None:
        return

    runs = data.get("runs", [])
    latest_pass = runs[0].get("pass_rate") if runs else None
    latest_agree = runs[0].get("inter_judge_agreement") if runs else None

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Eval Runs", len(runs))
    c2.metric("Latest Pass Rate", f"{latest_pass:.1%}" if isinstance(latest_pass, float) else "n/a")
    c3.metric("Judge Agreement", f"{latest_agree:.1%}" if isinstance(latest_agree, float) else "n/a")
    c4.metric("Pending Reviews / DLQ", f"{data.get('pending_judge_reviews', 0)} / {data.get('outbox_dlq_count', 0)}")

    st.subheader("Recent Eval Runs")
    st.dataframe(runs, use_container_width=True)

    col_left, col_right = st.columns(2)
    with col_left:
        st.subheader("Failing Cases (Latest Run)")
        st.dataframe(data.get("failing_cases", []), use_container_width=True)

        st.subheader("Guardrail Blocks by Category")
        gr = data.get("guardrail_summary", [])
        if gr:
            st.bar_chart({f"{x['action']}:{x['attack_category']}": x["count"] for x in gr})
        else:
            st.info("No guardrail events recorded yet.")

    with col_right:
        st.subheader("Cost Trends (micro-USD)")
        costs = data.get("cost_trends", [])
        if costs:
            st.bar_chart({f"{x['month_key']}:{x['source']}": x["total_microusd"] for x in costs})
        else:
            st.info("No cost ledger entries recorded yet.")

        st.subheader("Monitoring Alerts (Drift / Budget / Attack Spikes / DLQ)")
        st.dataframe(data.get("alerts", []), use_container_width=True)


if __name__ == "__main__":
    main()
