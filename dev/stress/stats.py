"""The numbers a stage's samples come to: count, percentiles by nearest rank,
mean and max (OpenClaw's bench reports the same five), and each second's
worst, for the charts that show a stutter as a spike."""

import math

PERCENTILES = (50, 95, 99)


def nearest_rank(ordered, percentile):
    """The value at `percentile` of an ordered list, by nearest rank: the
    smallest value with at least that share of the list at or below it."""
    if not ordered:
        return None
    rank = math.ceil(percentile / 100 * len(ordered))
    return ordered[max(rank, 1) - 1]


def summary(values):
    """count, p50, p95, p99, mean, max and total of a stage's values (seconds,
    or a count for a stage that counts); None for a stage with none."""
    ordered = sorted(v for v in values if not math.isnan(v))
    if not ordered:
        return None
    found = {"count": len(ordered)}
    for percentile in PERCENTILES:
        found[f"p{percentile}"] = nearest_rank(ordered, percentile)
    total = math.fsum(ordered)
    found["mean"] = total / len(ordered)
    found["max"] = ordered[-1]
    found["total"] = total
    return found


def worst_each_second(samples, start):
    """[(second since `start`, the worst value in it)] for (at, value) samples:
    a chart's line, where a stall shows as a spike."""
    worst = {}
    for at, value in samples:
        if math.isnan(value):
            continue
        second = int(at - start)
        if value > worst.get(second, -math.inf):
            worst[second] = value
    return sorted(worst.items())
