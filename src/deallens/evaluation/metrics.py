"""Retrieval metrics over graded relevance, and bootstrap confidence intervals.

Every metric takes `grades`: the relevance grade of each result, in ranked order (0 = not
relevant). `min_grade` sets what counts as relevant: 2 for strict scores, 1 for lenient ones
(see deallens.evaluation.golden for the grades).
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
import numpy.typing as npt


def hit_at_k(grades: Sequence[int], k: int, min_grade: int = 2) -> float:
    """1 if any of the top k results is relevant, else 0."""
    return float(any(g >= min_grade for g in grades[:k]))


def recall_at_k(grades: Sequence[int], n_relevant: int, k: int, min_grade: int = 2) -> float:
    """Share of all relevant passages found in the top k."""
    if n_relevant == 0:
        return 0.0
    return sum(g >= min_grade for g in grades[:k]) / n_relevant


def reciprocal_rank(grades: Sequence[int], k: int, min_grade: int = 2) -> float:
    """1 / rank of the first relevant result in the top k, or 0 if there is none."""
    for rank, grade in enumerate(grades[:k], 1):
        if grade >= min_grade:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(grades: Sequence[int], relevant_grades: Sequence[int], k: int) -> float:
    """Normalized discounted cumulative gain with gain 2^grade - 1.

    `relevant_grades` are the grades of every relevant passage, found or not: the ideal
    ranking puts them first, best first.
    """

    def dcg(gs: Sequence[int]) -> float:
        return sum((2.0**g - 1) / math.log2(rank + 1) for rank, g in enumerate(gs[:k], 1))

    ideal = dcg(sorted(relevant_grades, reverse=True))
    return dcg(grades) / ideal if ideal else 0.0


def bootstrap_ci(
    values: Sequence[float] | npt.NDArray[np.float64],
    n_resamples: int = 2_000,
    confidence: float = 0.95,
    seed: int = 13,
) -> tuple[float, float, float]:
    """Mean and percentile bootstrap interval, resampling questions with replacement."""
    data = np.asarray(values, dtype=np.float64)
    if data.size == 0:
        return (math.nan, math.nan, math.nan)
    rng = np.random.default_rng(seed)
    means = data[rng.integers(0, data.size, (n_resamples, data.size))].mean(axis=1)
    tail = (1 - confidence) / 2 * 100
    low, high = np.percentile(means, [tail, 100 - tail])
    return (float(data.mean()), float(low), float(high))


def paired_difference_ci(
    a: Sequence[float] | npt.NDArray[np.float64],
    b: Sequence[float] | npt.NDArray[np.float64],
    n_resamples: int = 2_000,
    confidence: float = 0.95,
    seed: int = 13,
) -> tuple[float, float, float]:
    """Mean of a - b over the same questions, with a bootstrap interval.

    Paired: each resample draws questions, not scores, so both variants are scored on the
    same draw. An interval that excludes 0 means the difference is unlikely to be chance.
    """
    first, second = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    if first.shape != second.shape:
        raise ValueError("paired scores need the same questions in the same order")
    return bootstrap_ci(first - second, n_resamples, confidence, seed)
