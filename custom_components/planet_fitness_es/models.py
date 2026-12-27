"""Typed data models and parsers for Planet Fitness España."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from enum import StrEnum
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .const import (
    ALL_WEEKDAYS,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DEFAULT_TIMEZONE,
    PORTAL_ALLOWED_HOST,
    PORTAL_BASE_URL,
)

_ZONED_DT_RE = re.compile(r"^(.+?)(?:\[([^\]]+)\])?$")


class SlotAvailabilityStatus(StrEnum):
    """Explicit classification of PF Cuts / appointment availability."""

    AVAILABLE = "available"
    NO_SLOTS = "no_slots"
    AGENDA_NOT_PUBLISHED = "agenda_not_published"
    CLUB_CLOSED = "club_closed"
    SERVICE_NOT_INCLUDED = "service_not_included"


class OccupancyLevel(StrEnum):
    """Normalized club occupancy level from Magicline utilization limits."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    NOT_PUBLISHED = "not_published"


def parse_zone(zone_id: str | None) -> ZoneInfo:
    """Resolve an IANA timezone name safely, falling back to Europe/Madrid."""
    if zone_id:
        try:
            return ZoneInfo(zone_id)
        except ZoneInfoNotFoundError:
            pass
    return ZoneInfo(DEFAULT_TIMEZONE)


def parse_magicline_datetime(
    raw: str | None, fallback_zone: str = DEFAULT_TIMEZONE
) -> datetime | None:
    """Parse Java ZonedDateTime strings like '2026-12-28T07:20:00.000+01:00[Europe/Madrid]'."""
    if not raw or not isinstance(raw, str):
        return None
    match = _ZONED_DT_RE.match(raw.strip())
    if not match:
        return None
    iso_part, bracket_zone = match.group(1), match.group(2)
    iso_part = iso_part.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_part)
    except ValueError:
        return None
    tz = parse_zone(bracket_zone or fallback_zone)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def parse_magicline_date(raw: str | None) -> date | None:
    """Parse a date string (YYYY-MM-DD or full ZonedDateTime)."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            pass
    dt = parse_magicline_datetime(text)
    return dt.date() if dt else None


def build_portal_url(path: str) -> str:
    """Build and validate an official miembro.planetfitness.es deep link (no secrets)."""
    if not path or "://" in path or path.startswith("//") or ".." in path:
        raise ValueError(f"Refusing invalid or non-official portal path: {path}")
    clean_path = "/" + path.lstrip("/")
    url = f"{PORTAL_BASE_URL}{clean_path}"
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != PORTAL_ALLOWED_HOST:
        raise ValueError(f"Refusing non-official portal URL: {url}")
    if parsed.query or parsed.fragment:
        raise ValueError("Portal URLs must not include query parameters or fragments")
    return url


def opaque_hash(value: str) -> str:
    """Return a stable opaque 16-char hex digest independent of raw PII."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class WhitelabelConfig:
    """Public whitelabel configuration discovered from /whitelabelconfigs/web."""

    tenant_name: str
    public_facility_group: str | None
    platform_name: str = "Planet Fitness España"


@dataclass(frozen=True)
class StudioSummary:
    """Summary of a Planet Fitness España club."""

    studio_id: int
    name: str
    zone_id: str = DEFAULT_TIMEZONE
    city: str | None = None
    country_code: str = "ES"


@dataclass(frozen=True)
class OpeningHourEntry:
    """One weekday opening-hours rule returned by Magicline."""

    day_from: str
    day_to: str
    time_from: str
    time_to: str


@dataclass(frozen=True)
class ClosingPeriod:
    """A temporary studio closure date range from closingHoursDtos."""

    start_date: date
    end_date: date


@dataclass(frozen=True)
class StudioDetail:
    """Detailed club metadata including opening hours and closures."""

    studio_id: int
    name: str
    zone_id: str = DEFAULT_TIMEZONE
    opening_hours: tuple[OpeningHourEntry, ...] = ()
    closing_periods: tuple[ClosingPeriod, ...] = ()


@dataclass(frozen=True)
class BenefitSummary:
    """A bookable single-appointment service (e.g. PF Cuts Hombre/Mujer)."""

    benefit_id: int
    name: str
    duration_minutes: int | None = None
    category_key: str | None = None
    usable: bool | None = None


@dataclass(frozen=True)
class AppointmentSlot:
    """One available bookable single-appointment slot."""

    studio_id: int
    benefit_id: int
    start: datetime
    end: datetime
    raw_start: str
    raw_end: str
    resource_ids: tuple[int, ...] = ()
    resource_label: str | None = None
    bookable: bool = True
    already_booked: bool = False
    on_waiting_list: bool = False

    @property
    def stable_key(self) -> str:
        """Stable opaque deduplication key across polls, reloads, and restarts."""
        start_utc = self.start.astimezone(UTC).strftime("%Y%m%dT%H%MZ")
        res = ",".join(str(r) for r in sorted(self.resource_ids)) or "any"
        return f"{self.studio_id}:{self.benefit_id}:{start_utc}:{res}"


@dataclass(frozen=True)
class SlotFilter:
    """Weekday and local time-of-day filter for PF Cuts slots and alerts."""

    weekdays: tuple[str, ...] = ALL_WEEKDAYS
    time_from: str = DEFAULT_CUTS_TIME_FROM
    time_to: str = DEFAULT_CUTS_TIME_TO

    @property
    def is_active(self) -> bool:
        return (
            set(self.weekdays) != set(ALL_WEEKDAYS)
            or self.time_from != DEFAULT_CUTS_TIME_FROM
            or self.time_to != DEFAULT_CUTS_TIME_TO
        )

    def matches(self, slot: AppointmentSlot) -> bool:
        day_code = ALL_WEEKDAYS[slot.start.weekday()]
        if day_code not in self.weekdays:
            return False
        t_from = _parse_hhmm(self.time_from, time(0, 0))
        t_to = _parse_hhmm(self.time_to, time(23, 59))
        slot_t = slot.start.time().replace(second=0, microsecond=0)
        return t_from <= slot_t <= t_to

    def as_dict(self) -> dict[str, object]:
        return {
            "active": self.is_active,
            "weekdays": list(self.weekdays),
            "time_from": self.time_from,
            "time_to": self.time_to,
        }


def _parse_hhmm(raw: str, fallback: time) -> time:
    parts = raw.strip().split(":")
    if len(parts) < 2:
        return fallback
    try:
        hour, minute = int(parts[0]), int(parts[1])
        return time(hour, minute)
    except ValueError:
        return fallback


@dataclass(frozen=True)
class BenefitAvailability:
    """Availability snapshot for one single-appointment benefit in one club."""

    studio_id: int
    benefit_id: int
    benefit_name: str
    duration_minutes: int | None
    status: SlotAvailabilityStatus
    slots: tuple[AppointmentSlot, ...]
    next_available_slot: AppointmentSlot | None
    horizon_days: int
    booking_url: str
    usable: bool | None = None
    cost_amount: float | None = None
    cost_currency: str | None = None
    checked_at: datetime | None = None
    total_unfiltered_slots: int | None = None
    active_filter: dict[str, object] | None = None

    @property
    def available(self) -> bool:
        return self.status == SlotAvailabilityStatus.AVAILABLE and bool(self.slots)


@dataclass(frozen=True)
class UtilizationHour:
    """One hourly utilization bar (distinguishing live today vs historic average)."""

    hour: int
    percentage: int
    is_current: bool = False
    is_historic: bool = False


@dataclass(frozen=True)
class ClubOccupancy:
    """Club utilization snapshot, strictly separating live and historic data."""

    revealed: bool
    current_percentage: int | None = None
    level: OccupancyLevel = OccupancyLevel.NOT_PUBLISHED
    active_checkins: int | None = None
    low_limit: int | None = None
    normal_limit: int | None = None
    today_hourly: tuple[UtilizationHour, ...] = ()
    historic_weekday_hourly: dict[str, tuple[UtilizationHour, ...]] = field(
        default_factory=dict
    )


@dataclass(frozen=True)
class ClubSnapshot:
    """Combined club details, schedule, and occupancy data."""

    detail: StudioDetail
    occupancy: ClubOccupancy
    checked_at: datetime


@dataclass(frozen=True)
class CourseSession:
    """One scheduled group class in a club."""

    course_id: int
    benefit_id: int | None
    name: str
    start: datetime
    end: datetime
    studio_id: int
    studio_name: str
    description: str | None = None
    booked_participants: int | None = None
    max_participants: int | None = None
    waiting_list_active: bool = False
    canceled: bool = False
    bookable: bool = True


@dataclass(frozen=True)
class MemberBooking:
    """One personal upcoming or past booking from Mis reservas."""

    booking_id: str
    numeric_id: int | None
    title: str
    item_type: str
    start: datetime
    end: datetime
    studio_id: int | None = None
    studio_name: str | None = None
    status: str = "BOOKED"
    cancelable: bool | None = None


@dataclass(frozen=True)
class CancellationRule:
    """Result of GET /nox/v1/calendar/{id}/cancelationruleinfo."""

    can_cancel: bool
    cancelation_type: str | None = None
    last_possible_cancelation: datetime | None = None


@dataclass(frozen=True)
class AttendanceSummary:
    """Privacy-preserving attendance statistics derived from check-in history."""

    visits_30_days: int
    visits_year: int
    current_week_streak: int
    last_visit_date: date | None
    checked_at: datetime
