# ==========================================================
# FILE: tests/property/test_cost_and_idempotency_props.py
# PURPOSE: Hypothesis property-based tests for integer cost math & canonical hashing
# PART OF FLOW: Step 2 of 6 (proves invariants across thousands of random inputs)
# CALLED BY: pytest
# CALLS: agentproof.cost.pricing, agentproof.services.idempotency
# ==========================================================

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from agentproof.cost.pricing import PricingCalculator
from agentproof.services.idempotency import canonical_payload_hash

_CALC = PricingCalculator()
_MODELS = list(_CALC.config.models.keys())


@pytest.mark.property
@settings(max_examples=200)
@given(
    model=st.sampled_from(_MODELS),
    in_tok=st.integers(min_value=0, max_value=2_000_000),
    cached_tok=st.integers(min_value=0, max_value=2_000_000),
    out_tok=st.integers(min_value=0, max_value=2_000_000),
    reason_tok=st.integers(min_value=0, max_value=2_000_000),
)
def test_cost_is_always_non_negative_exact_int_and_sums_parts(
    model: str, in_tok: int, cached_tok: int, out_tok: int, reason_tok: int
) -> None:
    # [TEST][MONEY] No matter the token counts, costs are exact ints and sum cleanly.
    b = _CALC.compute_cost(model, in_tok, cached_tok, out_tok, reason_tok)
    assert type(b.total_microusd) is int
    assert b.total_microusd >= 0
    assert b.total_microusd == (
        b.input_cost_microusd + b.cached_input_cost_microusd + b.output_cost_microusd
    )


@pytest.mark.property
@settings(max_examples=200)
@given(
    model=st.sampled_from(_MODELS),
    n=st.integers(min_value=0, max_value=2_000_000),
)
def test_cached_input_never_costs_more_than_fresh_input(model: str, n: int) -> None:
    # [TEST][MONEY] Cached tokens must always be <= fresh input price.
    fresh = _CALC.compute_cost(model, input_tokens=n)
    cached = _CALC.compute_cost(model, cached_input_tokens=n)
    assert cached.total_microusd <= fresh.total_microusd


@pytest.mark.property
@settings(max_examples=200)
@given(
    model=st.sampled_from(_MODELS),
    a=st.integers(min_value=0, max_value=1_000_000),
    b=st.integers(min_value=0, max_value=1_000_000),
)
def test_reasoning_tokens_billed_identically_to_output_tokens(
    model: str, a: int, b: int
) -> None:
    # [TEST][MONEY] output=a, reasoning=b must equal output=a+b, reasoning=0.
    split = _CALC.compute_cost(model, output_tokens=a, reasoning_tokens=b)
    combined = _CALC.compute_cost(model, output_tokens=a + b, reasoning_tokens=0)
    assert split.total_microusd == combined.total_microusd


@pytest.mark.property
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
@given(
    model=st.sampled_from(_MODELS),
    base=st.integers(min_value=0, max_value=500_000),
    extra=st.integers(min_value=0, max_value=500_000),
)
def test_cost_is_monotonic_in_tokens(model: str, base: int, extra: int) -> None:
    # [TEST][MONEY] Adding more tokens can never decrease total cost.
    c1 = _CALC.compute_cost(model, input_tokens=base, output_tokens=base)
    c2 = _CALC.compute_cost(model, input_tokens=base + extra, output_tokens=base + extra)
    assert c2.total_microusd >= c1.total_microusd


@pytest.mark.property
@settings(max_examples=150)
@given(
    keys_values=st.dictionaries(
        keys=st.text(min_size=1, max_size=12, alphabet=st.characters(whitelist_categories=("Ll", "Nd"))),
        values=st.one_of(st.integers(-1000, 1000), st.text(max_size=20), st.booleans()),
        min_size=1,
        max_size=10,
    )
)
def test_canonical_payload_hash_is_key_order_invariant(keys_values: dict) -> None:
    # [TEST] Reversing dict insertion order must produce the exact same SHA-256 hash.
    reversed_dict = dict(reversed(list(keys_values.items())))
    assert canonical_payload_hash(keys_values) == canonical_payload_hash(reversed_dict)
