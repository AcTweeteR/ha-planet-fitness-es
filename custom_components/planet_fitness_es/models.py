"""Typed data models, strict pricing/booking enums, and parsers for Planet Fitness España."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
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
_HHMM_RE = re.compile(r"^(\d{2}):(\d{2})(?::\d{2})?$")
SUPPORTED_CURRENCIES: frozenset[str] = frozenset(
    {"EUR", "USD", "GBP", "CHF", "PLN", "SEK", "NOK", "DKK", "CZK"}
)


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
    VERY_HIGH = "very_high"
    CLOSED = "closed"
    NOT_PUBLISHED = "not_published"


class CostClassification(StrEnum):
    """Explicit pricing classification preventing unknown prices from becoming zero."""

    FREE = "free"
    INCLUDED_IN_MEMBERSHIP = "included_in_membership"
    CONTINGENT_REQUIRED = "contingent_required"
    PAID = "paid"
    NOT_AVAILABLE = "not_available"
    UNKNOWN = "unknown"


class BookingStatus(StrEnum):
    """Normalized reservation state from the provider."""

    BOOKED = "booked"
    WAITING_LIST = "waiting_list"
    PENDING = "pending"
    CANCELED = "canceled"
    UNKNOWN = "unknown"


class BookingOutcome(StrEnum):
    """Explicit outcome returned by booking and cancellation operations."""

    ALREADY_EXISTS = "already_exists"
    CONFIRMED = "confirmed"
    WAITING_LIST = "waiting_list"
    PENDING = "pending"
    REJECTED = "rejected"
    CANCELED = "canceled"
    UNKNOWN_RESULT = "unknown_result"


class CancellationPolicyStatus(StrEnum):
    """Strict fail-closed classification of cancellation policy responses."""

    ALLOWED = "allowed"
    ALLOWED_WITH_PENALTY = "allowed_with_penalty"
    FORBIDDEN = "forbidden"
    DEADLINE_EXPIRED = "deadline_expired"
    UNKNOWN_POLICY = "unknown_policy"
    INCOMPLETE_INFO = "incomplete_info"
    COMMUNICATION_ERROR = "communication_error"


def normalize_text(value: str | None) -> str:
    """Normalize Unicode accents, case, and whitespace for reliable comparisons."""
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", value)
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(without_marks.casefold().split())


def is_pf_cuts_service(name: str | None, category_key: str | None = None) -> bool:
    """Identify PF Cuts services regardless of case, spacing, or minor variations."""
    norm_cat = normalize_text(category_key)
    if norm_cat and ("pf cuts" in norm_cat or "pfcuts" in norm_cat):
        return True
    norm_name = normalize_text(name)
    compact = norm_name.replace("-", " ").replace("_", " ")
    return "pf cuts" in compact or "pfcuts" in compact or "peluqueria" in compact


def parse_decimal_amount(raw: object) -> Decimal | None:
    """Parse a finite non-negative monetary amount as exact Decimal without lossy rounding."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec < Decimal(0):
        return None
    # Preserve exact precision (never round 10.004 -> 10.00); normalize -0 to 0.00
    if dec == Decimal(0):
        return Decimal("0.00")
    return dec


def format_decimal_amount(amount: Decimal | None) -> str | None:
    """Format a Decimal preserving at least 2 decimals without losing sub-cent precision."""
    if amount is None:
        return None
    exp = amount.as_tuple().exponent
    if isinstance(exp, int) and exp < -2:
        return format(amount.normalize(), "f")
    return f"{amount:.2f}"


def parse_currency(raw: object) -> str | None:
    """Validate an explicitly supported 3-letter ISO 4217 currency code."""
    if not isinstance(raw, str):
        return None
    code = raw.strip().upper()
    return code if code in SUPPORTED_CURRENCIES else None


def parse_hhmm_strict(raw: str) -> time | None:
    """Strictly parse HH:MM (or HH:MM:SS) in 00:00..23:59."""
    if not isinstance(raw, str):
        return None
    match = _HHMM_RE.fullmatch(raw.strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return time(hour, minute)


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


def parse_booking_status(raw: str | None) -> BookingStatus:
    """Normalize Magicline booking status strings (missing -> UNKNOWN, never BOOKED)."""
    if not raw or not isinstance(raw, str):
        return BookingStatus.UNKNOWN
    upper = raw.strip().upper()
    if upper in ("BOOKED", "CONFIRMED", "CHECKED_IN", "ATTENDED", "ACTIVE"):
        return BookingStatus.BOOKED
    if upper in ("WAITING_LIST", "WAITLIST", "ON_WAITING_LIST"):
        return BookingStatus.WAITING_LIST
    if upper in ("PENDING", "REQUESTED", "RESERVED_PENDING"):
        return BookingStatus.PENDING
    if upper in ("CANCELED", "CANCELLED", "DECLINED", "REJECTED", "NO_SHOW_CANCELED"):
        return BookingStatus.CANCELED
    return BookingStatus.UNKNOWN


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
class PricingInfo:
    """Validated pricing information from the provider."""

    classification: CostClassification = CostClassification.UNKNOWN
    amount: Decimal | None = None
    currency: str | None = None
    consumes_contingent: bool = False
    tax_included: bool | None = None

    @property
    def is_bookable_cost_known(self) -> bool:
        """Return True only when pricing is definitively known for automated booking."""
        if self.classification in (
            CostClassification.FREE,
            CostClassification.INCLUDED_IN_MEMBERSHIP,
        ):
            return self.amount == Decimal(0)
        if self.classification == CostClassification.PAID:
            return self.amount is not None and self.currency is not None
        return False

    @property
    def is_known(self) -> bool:
        return self.is_bookable_cost_known

    def as_dict(self) -> dict[str, str | bool | None]:
        return {
            "classification": self.classification.value,
            "amount": format_decimal_amount(self.amount),
            "currency": self.currency,
            "consumes_contingent": self.consumes_contingent,
            "tax_included": self.tax_included,
        }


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

    @property
    def signature(self) -> str:
        return f"{','.join(sorted(self.weekdays))}|{self.time_from}|{self.time_to}"

    def matches(self, slot: AppointmentSlot) -> bool:
        day_code = ALL_WEEKDAYS[slot.start.weekday()]
        if day_code not in self.weekdays:
            return False
        t_from = parse_hhmm_strict(self.time_from) or time(0, 0)
        t_to = parse_hhmm_strict(self.time_to) or time(23, 59)
        slot_t = slot.start.time().replace(second=0, microsecond=0)
        return t_from <= slot_t <= t_to

    def as_dict(self) -> dict[str, object]:
        return {
            "active": self.is_active,
            "weekdays": list(self.weekdays),
            "time_from": self.time_from,
            "time_to": self.time_to,
        }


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
    category_key: str | None = None
    usable: bool | None = None
    pricing: PricingInfo = field(default_factory=PricingInfo)
    checked_at: datetime | None = None
    total_unfiltered_slots: int | None = None
    active_filter: dict[str, object] | None = None

    @property
    def available(self) -> bool:
        return self.status == SlotAvailabilityStatus.AVAILABLE and bool(self.slots)

    @property
    def cost_amount(self) -> float | None:
        return float(self.pricing.amount) if self.pricing.amount is not None else None

    @property
    def cost_currency(self) -> str | None:
        return self.pricing.currency


@dataclass(frozen=True)
class UtilizationHour:
    """One hourly utilization bar, separating observed live data from historic estimates."""

    hour: int
    percentage: int
    is_current: bool = False
    is_historic: bool = False
    observed: bool = True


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
    measured_at: datetime | None = None


@dataclass(frozen=True)
class MembershipSummary:
    """Non-sensitive membership metadata (no banking, IBAN, or personal address)."""

    plan_name: str | None = None
    renewal_date: date | None = None
    active: bool | None = None


@dataclass(frozen=True)
class ClubSnapshot:
    """Combined club details, schedule, occupancy, and optional membership metadata."""

    detail: StudioDetail
    occupancy: ClubOccupancy
    checked_at: datetime
    membership: MembershipSummary | None = None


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
    pricing: PricingInfo = field(default_factory=PricingInfo)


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
    benefit_id: int | None = None
    course_id: int | None = None
    resource_ids: tuple[int, ...] = ()
    status: str = "UNKNOWN"
    booking_status: BookingStatus = BookingStatus.UNKNOWN
    cancelable: bool | None = None


@dataclass(frozen=True)
class CancellationRule:
    """Strict fail-closed result of GET /nox/v1/calendar/{id}/cancelationruleinfo."""

    status: CancellationPolicyStatus
    can_cancel: bool
    has_penalty: bool = False
    penalty_amount: Decimal | None = None
    penalty_currency: str | None = None
    cancelation_type: str | None = None
    last_possible_cancelation: datetime | None = None
    reason: str | None = None


@dataclass(frozen=True)
class AttendanceSummary:
    """Privacy-preserving attendance statistics derived from check-in history."""

    visits_this_week: int
    visits_30_days: int
    visits_year: int
    current_week_streak: int
    last_visit_date: date | None
    days_since_last_visit: int | None
    checked_at: datetime
