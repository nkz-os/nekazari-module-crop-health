"""Whether a sensor's readings can state a result over a span: two separate questions.

An engine that takes extremes or totals over a window (MDS = max - min of a day) gives a
WRONG number, not a missing one, when readings are missing: a gap over the day's peak reads
as less trunk shrinkage, i.e. less water stress than there is. Such an engine asks this module
first and states "insufficient data" (None) when either answer is no:

1. Is the data recent? (``freshness``) The newest reading is at most MAX_READING_AGE_S older
   than now. This is the only comparison against the server clock.
2. Does the window have gaps? (``gaps``) The window is the span that ENDS AT THE NEWEST READING,
   not at now, so readings uploaded in batches, or a device clock somewhat off, do not read as
   a gap at the end. Inside it, no interval between readings (the window's start to the first
   reading included) is longer than the allowed gap.

The sensor's cadence is not declared anywhere crop-health can read, so it is deduced from the
window itself: the median interval between consecutive readings.

The constants below are sized for one-minute sensors and live only here.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass

# THE tolerable gap. Longer without a reading and the window
# cannot state its extremes. One hour over the day's minimum lowers MDS by about 3 % at most
# (synthetic daily curve; a design estimate, not measured). Only a sensor slower
# than MAX_GAP_S / GAP_FACTOR raises it (GAP_FACTOR x its median interval), so one missed
# reading of a slow sensor is not a gap. Sized for one-minute sensors.
MAX_GAP_S = 60 * 60.0
GAP_FACTOR = 3.0
# Freshness: the newest reading older than this and the result
# is not current. Room for loggers that upload in batches (a design choice, not measured).
MAX_READING_AGE_S = 120 * 60.0
# Fewer readings than this in the window: the median says nothing and the day's extremes cannot
# be placed (below one reading every two hours over 24 h).
MIN_READINGS = 12


@dataclass(frozen=True)
class Coverage:
    ok: bool
    reason: str  # "ok" | "stale" | "too_few_readings" | "gap"
    readings: int
    window_start: float | None
    window_end: float | None
    latest_age_s: float | None
    largest_gap_s: float | None
    allowed_gap_s: float | None


def freshness(latest_ts: float, *, now: float) -> bool:
    """Question 1: is the newest reading recent enough?"""
    return now - latest_ts <= MAX_READING_AGE_S


def gaps(timestamps: list[float], *, span_s: float) -> Coverage:
    """Question 2: over the span ending at the newest reading, is any interval too long?"""
    if not timestamps:
        return Coverage(False, "too_few_readings", 0, None, None, None, None, None)
    end = max(timestamps)
    start = end - span_s
    ts = sorted(t for t in timestamps if t >= start)
    if len(ts) < MIN_READINGS:
        return Coverage(False, "too_few_readings", len(ts), start, end, None, None, None)
    inner = [b - a for a, b in zip(ts, ts[1:])]
    allowed = max(MAX_GAP_S, GAP_FACTOR * statistics.median(inner))
    largest = max([ts[0] - start, *inner])
    ok = largest <= allowed
    return Coverage(ok, "ok" if ok else "gap", len(ts), start, end, None, largest, allowed)


def window_coverage(timestamps: list[float], *, span_s: float, now: float) -> Coverage:
    """Both questions, freshness first: a stale window is not judged for gaps."""
    if timestamps and not freshness(max(timestamps), now=now):
        return Coverage(False, "stale", len(timestamps), None, None, now - max(timestamps), None, None)
    cov = gaps(timestamps, span_s=span_s)
    age = now - cov.window_end if cov.window_end is not None else None
    return Coverage(cov.ok, cov.reason, cov.readings, cov.window_start, cov.window_end, age,
                    cov.largest_gap_s, cov.allowed_gap_s)
