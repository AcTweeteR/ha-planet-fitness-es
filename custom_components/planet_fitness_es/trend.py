"""Occupancy trend and quietest-hour helpers for Planet Fitness España.

The rolling least-squares trend algorithm with deadband and hysteresis is adapted
from pfau-occupancy-ha (MIT License, Copyright 2026 Dan Morgan).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from .models import UtilizationHour

_SECONDS_PER_HOUR = 3600.0


class OccupancyTrend(StrEnum):
    """Direction of club occupancy movement over a rolling window."""

    RISING = "rising"
    FALLING = "falling"
    STEADY = "steady"


@dataclass(frozen=True)
class OccupancySample:
    """One timestamped occupancy percentage observation (monotonic clock seconds)."""

    at: float
    percentage: int


@dataclass(frozen=True)
class TrendResult:
    """Computed rolling occupancy trend."""

    direction: OccupancyTrend
    gradient_per_hour: float
    samples: int
    established: bool


def measure_occupancy_trend(
    samples: Sequence[OccupancySample],
    *,
    min_gradient: float = 3.0,
    previous: OccupancyTrend = OccupancyTrend.STEADY,
) -> TrendResult:
    """Fit a least-squares line through samples with deadband and hysteresis."""
    ordered = sorted(samples, key=lambda s: s.at)
    count = len(ordered)
    if count < 2:
        return TrendResult(previous, 0.0, count, established=False)

    mean_t = sum(s.at for s in ordered) / count
    mean_p = sum(s.percentage for s in ordered) / count
    variance = sum((s.at - mean_t) ** 2 for s in ordered)
    if variance == 0:
        return TrendResult(previous, 0.0, count, established=False)

    covariance = sum((s.at - mean_t) * (s.percentage - mean_p) for s in ordered)
    gradient = covariance / variance * _SECONDS_PER_HOUR

    if gradient >= min_gradient:
        direction = OccupancyTrend.RISING
    elif gradient <= -min_gradient:
        direction = OccupancyTrend.FALLING
    else:
        direction = previous

    return TrendResult(
        direction=direction,
        gradient_per_hour=round(gradient, 2),
        samples=count,
        established=True,
    )


def prune_samples(
    samples: Sequence[OccupancySample],
    now: float,
    *,
    window_seconds: float = 7200.0,
    keep_at_least: int = 2,
) -> list[OccupancySample]:
    """Keep samples within the rolling window, retaining enough points to fit a line."""
    kept = [s for s in samples if now - s.at <= window_seconds]
    if len(kept) < keep_at_least:
        kept = list(samples)[-keep_at_least:]
    return kept


def find_quietest_hour(
    historic_hours: Sequence[UtilizationHour], *, after_hour: int | None = None
) -> UtilizationHour | None:
    """Return the lowest-occupancy hour from a club's historic hourly profile."""
    candidates = [
        h for h in historic_hours if after_hour is None or h.hour >= after_hour
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda h: (h.percentage, h.hour))
