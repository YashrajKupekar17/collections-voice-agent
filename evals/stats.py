"""Uncertainty for eval rates. Small eval sets give wide ranges; every rate is printed with one.

Wilson score interval, 95%: the usual interval for a pass rate on small samples (it stays inside 0-100%
and is sensible at 0/n and n/n, where the normal approximation breaks). Runs of one scenario repeated at
temperature 0 are not independent, so the real uncertainty is wider than the count of runs suggests.
"""

from math import sqrt

Z = 1.96


def wilson(k, n):
    """95% interval for k successes in n trials, as (low, high) fractions."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    centre = (p + Z * Z / (2 * n)) / (1 + Z * Z / n)
    half = Z * sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / (1 + Z * Z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def rate(k, n):
    """'18/22 (82%, 95% CI 62-93%)'."""
    if n == 0:
        return "n/a"
    low, high = wilson(k, n)
    return f"{k}/{n} ({k / n:.0%}, 95% CI {100 * low:.0f}-{100 * high:.0f}%)"
