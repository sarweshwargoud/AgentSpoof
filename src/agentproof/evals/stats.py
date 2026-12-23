# ==========================================================
# FILE: src/agentproof/evals/stats.py
# PURPOSE: Bootstrap 95% CI, paired significance test, Cohen's kappa, percentiles, flakiness
# PART OF FLOW: Step 3 of 6 (trustworthy statistical measurement!)
# CALLED BY: evals/judges.py, evals/runner.py, evals/compare.py, tests
# CALLS: numpy
# ==========================================================

from __future__ import annotations

import numpy as np


# Bootstrap CI = resample your observed scores thousands of times with replacement to see
# the likely true range (e.g., pass rate 88% with 95% CI [80%, 95%]). Prevents over-trusting tiny sets!
def bootstrap_confidence_interval(
    values: list[float],
    confidence_level: float = 0.95,
    iterations: int = 2000,
    seed: int = 42,
) -> tuple[float, float, float]:
    # WHAT: Computes (mean, ci_low, ci_high) via reproducible percentile bootstrap.
    # WHY: Reporting only "pass rate = 85%" hides uncertainty; 95% CI tells engineers how sure we are.
    # INPUT -> OUTPUT: [1, 1, 0, 1, ...] -> (mean, low, high).
    if not values:
        return 0.0, 0.0, 0.0
    arr = np.asarray(values, dtype=np.float64)
    mean = float(np.mean(arr))
    if len(arr) == 1:
        return round(mean, 4), round(mean, 4), round(mean, 4)

    rng = np.random.default_rng(seed)
    indices = rng.integers(0, len(arr), size=(iterations, len(arr)))
    sample_means = arr[indices].mean(axis=1)
    alpha = 1.0 - confidence_level
    low = float(np.quantile(sample_means, alpha / 2.0))
    high = float(np.quantile(sample_means, 1.0 - alpha / 2.0))
    return round(mean, 4), round(low, 4), round(high, 4)


def paired_bootstrap_pvalue(
    baseline_scores: list[float],
    candidate_scores: list[float],
    iterations: int = 2000,
    seed: int = 42,
) -> float:
    # WHAT: One-sided paired bootstrap p-value testing H0: candidate_mean >= baseline_mean.
    # WHY: Regression gate uses statistical significance, NOT raw difference, so 1 noisy case
    #      won't falsely block a PR while a real prompt regression definitely exits 1!
    # INPUT -> OUTPUT: (base, cand) -> p-value in [0, 1] (small = statistically significant drop).
    if not baseline_scores or len(baseline_scores) != len(candidate_scores):
        return 1.0
    diffs = np.asarray(candidate_scores, dtype=np.float64) - np.asarray(baseline_scores, dtype=np.float64)
    observed = float(np.mean(diffs))
    if observed >= 0:
        return 1.0

    # Center diffs under null hypothesis (mean = 0) and measure how often a drop <= observed happens by chance
    rng = np.random.default_rng(seed)
    centered = diffs - observed
    idx = rng.integers(0, len(diffs), size=(iterations, len(diffs)))
    boot_means = centered[idx].mean(axis=1)
    p_val = float(np.mean(boot_means <= observed))
    return round(p_val, 4)


# Cohen's kappa = agreement between two raters corrected for pure luck/chance!
# 1.0 = perfect agreement, 0.0 = random guessing, >0.6 = substantial, >0.8 = strong.
def cohens_kappa(rater_a: list[int], rater_b: list[int]) -> float:
    # WHAT: Computes Cohen's kappa between two binary/categorical label lists.
    # WHY: If 90% of outputs pass, a dumb judge that ALWAYS says "pass" gets 90% raw agreement
    #      but Cohen's kappa = 0.0! Kappa exposes lazy judges immediately.
    # INPUT -> OUTPUT: ([1,0,1,1], [1,0,0,1]) -> 0.5.
    if not rater_a or len(rater_a) != len(rater_b):
        return 0.0
    n = len(rater_a)
    po = sum(1 for a, b in zip(rater_a, rater_b, strict=True) if a == b) / n
    labels = sorted(set(rater_a) | set(rater_b))
    pe = sum((rater_a.count(lbl) / n) * (rater_b.count(lbl) / n) for lbl in labels)
    if abs(1.0 - pe) < 1e-12:
        return 1.0 if po == 1.0 else 0.0
    return round((po - pe) / (1.0 - pe), 4)


def percent_agreement(rater_a: list[int], rater_b: list[int]) -> float:
    if not rater_a or len(rater_a) != len(rater_b):
        return 0.0
    return round(sum(1 for a, b in zip(rater_a, rater_b, strict=True) if a == b) / len(rater_a), 4)


def percentiles(values: list[int | float]) -> dict[str, float]:
    # WHAT: Computes p50 (median), p95, and p99 latencies.
    # WHY: Averages hide slow tail latency—if p99 hits 10s, 1 in 100 Indian users churns.
    if not values:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0}
    arr = np.asarray(values, dtype=np.float64)
    return {
        "p50": round(float(np.quantile(arr, 0.50)), 2),
        "p95": round(float(np.quantile(arr, 0.95)), 2),
        "p99": round(float(np.quantile(arr, 0.99)), 2),
    }


def is_flaky_outcomes(outcomes: list[bool]) -> bool:
    # WHAT: Returns True if repeated runs of the same case both passed AND failed.
    # WHY: Detects non-deterministic LLM behavior so flaky cases don't masquerade as regressions.
    return len(set(outcomes)) > 1
