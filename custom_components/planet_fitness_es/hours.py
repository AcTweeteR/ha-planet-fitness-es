"""DST-safe opening-hours evaluator for Magicline studio schedules.

The wall-clock expansion and midnight-wrapping design is adapted from
pfau-occupancy-ha (MIT License, Copyright 2026 Dan Morgan) and tailored
to Magicline's `openingHours` and `closingHoursDtos` payloads.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

from .models import ClosingPeriod, OpeningHourEntry

_DAY_TO_INDEX: dict[str, int] = {
    "MONDAY": 0,
    "TUESDAY": 1,
    "WEDNESDAY": 2,
    "THURSDAY": 3,
    "FRIDAY": 4,
    "SATURDAY": 5,
    "SUNDAY": 6,
}

_MINUTES_PER_DAY = 24 * 60
_LOOKAHEAD_DAYS = 8


@dataclass(frozen=True)
class TimeSpan:
    """An opening window on one weekday, in minutes from midnight."""

    weekday: int
    start: int
    end: int

    def as_text(self) -> str:
        return f"{_format_clock(self.start)}-{_format_clock(self.end)}"


@dataclass(frozen=True)
class ClubHours:
    """Evaluates whether a club is currently open and when it next changes."""

    spans: tuple[TimeSpan, ...]
    closing_periods: tuple[ClosingPeriod, ...] = ()

    def is_closed_date(self, day: date) -> bool:
        return any(p.start_date <= day <= p.end_date for p in self.closing_periods)

    def is_open_at(self, moment: datetime) -> bool:
        if not self.spans:
            return False
        first_day = moment.date() - timedelta(days=1)
        for start, end in _expand(
            self.spans, self.closing_periods, first_day, 3, moment.tzinfo
        ):
            if start <= moment < end:
                return True
        return False

    def next_change(self, moment: datetime) -> datetime | None:
        if not self.spans:
            return None
        current = self.is_open_at(moment)
        for edge in self._boundaries(moment):
            if edge <= moment:
                continue
            if self.is_open_at(edge) != current:
                return edge
        return None

    def today_windows(self, day: date) -> list[str]:
        if self.is_closed_date(day):
            return []
        return [
            span.as_text() for span in self.spans if span.weekday == day.weekday()
        ]

    def special_hours_info(self, day: date) -> dict[str, object]:
        """Detect holiday closures or shortened/special schedules compared to normal weekdays."""
        if self.is_closed_date(day):
            return {"is_special": True, "reason": "closing_period", "windows": []}
        windows = self.today_windows(day)
        if not self.spans:
            return {"is_special": False, "reason": None, "windows": windows}
        if not windows:
            return {"is_special": True, "reason": "closed_weekday", "windows": []}

        # Compare weekdays (Mon-Fri) against the modal weekday schedule to catch holiday hours
        if day.weekday() < 5:
            weekday_patterns: dict[tuple[str, ...], int] = {}
            for wd in range(5):
                pat = tuple(s.as_text() for s in self.spans if s.weekday == wd)
                if pat:
                    weekday_patterns[pat] = weekday_patterns.get(pat, 0) + 1
            if weekday_patterns:
                modal_pat = max(weekday_patterns.items(), key=lambda kv: kv[1])[0]
                if tuple(windows) != modal_pat and weekday_patterns[modal_pat] >= 2:
                    return {
                        "is_special": True,
                        "reason": "reduced_or_special_hours",
                        "windows": windows,
                        "typical_windows": list(modal_pat),
                    }
        return {"is_special": False, "reason": None, "windows": windows}

    def is_closed_range(self, start_day: date, end_day: date) -> bool:
        """Return True if every day in [start_day, end_day] is closed."""
        if not self.spans:
            return False
        cur = start_day
        while cur <= end_day:
            if not self.is_closed_date(cur) and any(
                span.weekday == cur.weekday() for span in self.spans
            ):
                return False
            cur += timedelta(days=1)
        return True

    def _boundaries(self, moment: datetime) -> list[datetime]:
        first_day = moment.date() - timedelta(days=1)
        edges: set[datetime] = set()
        for start, end in _expand(
            self.spans,
            self.closing_periods,
            first_day,
            _LOOKAHEAD_DAYS + 2,
            moment.tzinfo,
        ):
            edges.add(start)
            edges.add(end)
        return sorted(edges)


def build_club_hours(
    opening_hours: Sequence[OpeningHourEntry],
    closing_periods: Sequence[ClosingPeriod] = (),
) -> ClubHours:
    """Convert Magicline openingHours entries into a ClubHours evaluator."""
    spans: list[TimeSpan] = []
    for entry in opening_hours:
        start_day = _DAY_TO_INDEX.get(entry.day_from.upper())
        end_day = _DAY_TO_INDEX.get(entry.day_to.upper())
        if start_day is None or end_day is None:
            continue
        start_min = _parse_hms(entry.time_from)
        end_min = _parse_hms(entry.time_to)
        if start_min is None or end_min is None:
            continue
        # Magicline represents midnight closing as "00:00:00" (or wraps past midnight).
        if end_min == 0 and start_min == 0:
            end_min = _MINUTES_PER_DAY
        elif end_min <= start_min:
            end_min += _MINUTES_PER_DAY
        spans.extend(
            TimeSpan(weekday=weekday, start=start_min, end=end_min)
            for weekday in _iter_days(start_day, end_day)
        )
    return ClubHours(spans=tuple(spans), closing_periods=tuple(closing_periods))


def _iter_days(start_day: int, end_day: int) -> Iterator[int]:
    day = start_day
    for _ in range(7):
        yield day
        if day == end_day:
            break
        day = (day + 1) % 7


def _parse_hms(text: str) -> int | None:
    parts = text.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hours, minutes = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    total = hours * 60 + minutes
    if not 0 <= total <= _MINUTES_PER_DAY:
        return None
    return total


def _format_clock(minutes: int) -> str:
    if minutes == _MINUTES_PER_DAY:
        return "24:00"
    minutes %= _MINUTES_PER_DAY
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _expand(
    spans: tuple[TimeSpan, ...],
    closing_periods: tuple[ClosingPeriod, ...],
    first_day: date,
    days: int,
    tz: tzinfo | None,
) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        if any(p.start_date <= day <= p.end_date for p in closing_periods):
            continue
        out.extend(
            (_at(day, span.start, tz), _at(day, span.end, tz))
            for span in spans
            if span.weekday == day.weekday()
        )
    return out


def _at(day: date, minutes: int, tz: tzinfo | None) -> datetime:
    """Attach wall-clock timezone after adding offset so DST transitions stay accurate."""
    naive = datetime.combine(day, time.min) + timedelta(minutes=minutes)
    return naive.replace(tzinfo=tz)
