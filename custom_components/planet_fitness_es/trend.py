"""Occupancy trend, best-window, and historic comparison helpers.

The rolling least-squares trend algorithm with deadband and hysteresis is adapted
from pfau-occupancy-ha (MIT License, Copyright 2026 Dan Morgan).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from .models import UtilizationHour

_SECONDS_PER_HOUR = 3600.0
_MAX_SAMPLE_GAP_SECONDS = 3600.0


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


@dataclass(frozen=True)
class HistoricComparison:
    """Comparison of live occupancy percentage against the typical historic hour."""

    live_percentage: int
    historic_percentage: int
    delta_percentage: int
    status: str  # "quieter_than_usual", "typical", "busier_than_usual"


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
    """Keep recent samples within the window, resetting across long outage gaps."""
    ordered = sorted(samples, key=lambda s: s.at)
    if len(ordered) >= 2 and ordered[-1].at - ordered[-2].at > _MAX_SAMPLE_GAP_SECONDS:
        return [ordered[-1]]
    kept = [s for s in ordered if now - s.at <= window_seconds]
    if len(kept) < keep_at_least:
        kept = ordered[-keep_at_least:]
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


def find_best_window(
    historic_hours: Sequence[UtilizationHour],
    *,
    after_hour: int | None = None,
    window_hours: int = 2,
) -> dict[str, int | str] | None:
    """Find the lowest-average contiguous training window in the historic profile."""
    candidates = sorted(
        (h for h in historic_hours if after_hour is None or h.hour >= after_hour),
        key=lambda h: h.hour,
    )
    if not candidates:
        return None
    if len(candidates) < window_hours:
        best = min(candidates, key=lambda h: (h.percentage, h.hour))
        return {
            "start_hour": best.hour,
            "end_hour": (best.hour + 1) % 24,
            "label": f"{best.hour:02d}:00-{(best.hour + 1) % 24:02d}:00",
            "average_percentage": best.percentage,
        }

    best_win: tuple[float, int, int] | None = None
    for idx in range(len(candidates) - window_hours + 1):
        chunk = candidates[idx : idx + window_hours]
        if all(
            chunk[i + 1].hour == chunk[i].hour + 1 for i in range(len(chunk) - 1)
        ):
            avg = sum(h.percentage for h in chunk) / window_hours
            key = (avg, chunk[0].hour, chunk[-1].hour + 1)
            if best_win is None or key < best_win:
                best_win = key

    if best_win is None:
        best = min(candidates, key=lambda h: (h.percentage, h.hour))
        return {
            "start_hour": best.hour,
            "end_hour": (best.hour + 1) % 24,
            "label": f"{best.hour:02d}:00-{(best.hour + 1) % 24:02d}:00",
            "average_percentage": best.percentage,
        }

    avg, start_h, end_h = best_win
    return {
        "start_hour": start_h,
        "end_hour": end_h % 24,
        "label": f"{start_h:02d}:00-{end_h % 24:02d}:00",
        "average_percentage": round(avg),
    }


def compare_to_historic(
    live_percentage: int | None,
    historic_hours: Sequence[UtilizationHour],
    current_hour: int,
    *,
    band: int = 8,
) -> HistoricComparison | None:
    """Compare live occupancy % against the historic profile for this weekday & hour."""
    if live_percentage is None:
        return None
    match = next((h for h in historic_hours if h.hour == current_hour), None)
    if match is None:
        return None
    delta = live_percentage - match.percentage
    if delta <= -band:
        status = "quieter_than_usual"
    elif delta >= band:
        status = "busier_than_usual"
    else:
        status = "typical"
    return HistoricComparison(
        live_percentage=live_percentage,
        historic_percentage=match.percentage,
        delta_percentage=delta,
        status=status,
    )


def upcoming_expected_hours(
    historic_hours: Sequence[UtilizationHour],
    current_hour: int,
    *,
    limit: int = 4,
) -> list[dict[str, int | bool]]:
    """Return the next historic forecast bars (explicitly marked as estimates)."""
    future = sorted(
        (h for h in historic_hours if h.hour > current_hour), key=lambda h: h.hour
    )
    return [
        {"hour": h.hour, "percentage": h.percentage, "is_estimate": True}
        for h in future[:limit]
    ]
