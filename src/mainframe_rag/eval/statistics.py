"""Seeded percentile-bootstrap confidence intervals for the harness gate.

Stdlib only; random.Random(seed) keeps CIs reproducible, which the promotion gate needs.
Paired deltas: retrieval is deterministic against the pinned snapshot, so per-entry
candidate - baseline differences measure the change, not run-to-run noise.
"""

from __future__ import annotations

import random
from collections.abc import Sequence

DEFAULT_RESAMPLES = 2000
DEFAULT_SEED = 0
DEFAULT_ALPHA = 0.05


def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated percentile of pre-sorted values."""
    if not sorted_values:
        raise ValueError("percentile of empty sequence")
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q / 100.0 * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def _bootstrap_mean(
    values: Sequence[float], resamples: int, seed: int, alpha: float
) -> tuple[float, float]:
    if not values:
        raise ValueError("bootstrap of empty sequence")
    rng = random.Random(seed)
    stats: list[float] = []
    n = len(values)
    for _ in range(resamples):
        stats.append(sum(values[rng.randrange(n)] for _ in range(n)) / n)
    stats.sort()
    lo = _percentile(stats, 100.0 * (alpha / 2.0))
    hi = _percentile(stats, 100.0 * (1.0 - alpha / 2.0))
    return lo, hi


def ci95(
    values: Sequence[float],
    *,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
    alpha: float = DEFAULT_ALPHA,
) -> tuple[float, float] | None:
    """95% percentile-bootstrap CI of the mean; None for empty input, never a fabricated CI."""
    if not values:
        return None
    return _bootstrap_mean(list(values), resamples, seed, alpha)


def ci95_paired(
    pairs: Sequence[tuple[float, float]],
    *,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
    alpha: float = DEFAULT_ALPHA,
) -> tuple[float, float] | None:
    """95% CI of mean(candidate - baseline) over paired per-entry values.
    None for empty input."""
    if not pairs:
        return None
    deltas = [c - b for c, b in pairs]
    return _bootstrap_mean(deltas, resamples, seed, alpha)


def ci_excludes_zero(ci: tuple[float, float], *, improvement: bool) -> bool:
    """True when the CI clears zero on the improvement side: lower bound > 0 when
    larger is better (`improvement`), else upper bound < 0."""
    lo, hi = ci
    return lo > 0.0 if improvement else hi < 0.0
