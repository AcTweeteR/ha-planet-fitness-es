"""Services for Planet Fitness España (read queries & strictly guarded bookings)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import voluptuous as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .api import PlanetFitnessError
from .const import (
    ALL_WEEKDAYS,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DEFAULT_HORIZON_DAYS,
    DEFAULT_TIMEZONE,
    DOMAIN,
    MAX_HORIZON_DAYS,
    MIN_HORIZON_DAYS,
    SERVICE_BOOK_APPOINTMENT,
    SERVICE_BOOK_CLASS,
    SERVICE_CANCEL_BOOKING,
    SERVICE_CHECK_AVAILABILITY,
    SERVICE_GET_ATTENDANCE_SUMMARY,
    SERVICE_GET_CLUB_STATUS,
    SERVICE_LIST_BOOKINGS,
)
from .coordinator import (
    PlanetFitnessConfigEntry,
    PlanetFitnessRuntimeData,
    _apply_slot_filter,
)
from .hours import build_club_hours
from .models import (
    BenefitAvailability,
    BookingOutcome,
    BookingStatus,
    CancellationPolicyStatus,
    MemberBooking,
    PricingInfo,
    SlotFilter,
    normalize_text,
    parse_currency,
    parse_decimal_amount,
    parse_hhmm_strict,
    parse_magicline_datetime,
    parse_zone,
)
from .trend import (
    compare_to_historic,
    find_best_window,
    find_quietest_hour,
    upcoming_expected_hours,
)

_LOGGER = logging.getLogger(__name__)
_WRITE_LOCKS: dict[str, asyncio.Lock] = {}

CHECK_AVAILABILITY_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Optional("benefit_id"): vol.Coerce(int),
        vol.Optional("horizon_days", default=DEFAULT_HORIZON_DAYS): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_HORIZON_DAYS, max=MAX_HORIZON_DAYS)
        ),
        vol.Optional("start_date"): cv.string,
        vol.Optional("weekdays"): vol.All(cv.ensure_list, [vol.In(ALL_WEEKDAYS)]),
        vol.Optional("time_from"): cv.string,
        vol.Optional("time_to"): cv.string,
        vol.Optional("use_cached", default=False): cv.boolean,
        vol.Optional("before_next_booking", default=False): cv.boolean,
    }
)

LIST_BOOKINGS_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
    }
)

GET_CLUB_STATUS_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
    }
)

GET_ATTENDANCE_SUMMARY_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
    }
)

BOOK_APPOINTMENT_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("club_name"): cv.string,
        vol.Required("benefit_id"): vol.Coerce(int),
        vol.Required("service_name"): cv.string,
        vol.Required("start_datetime"): cv.string,
        vol.Required("end_datetime"): cv.string,
        vol.Required("acknowledged_cost"): vol.Any(int, float, str),
        vol.Optional("acknowledged_currency", default="EUR"): cv.string,
        vol.Required("acknowledged_terms"): cv.boolean,
        vol.Required("confirm"): cv.boolean,
    }
)

BOOK_CLASS_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("club_name"): cv.string,
        vol.Required("course_id"): vol.Coerce(int),
        vol.Required("class_name"): cv.string,
        vol.Required("start_datetime"): cv.string,
        vol.Required("end_datetime"): cv.string,
        vol.Required("acknowledged_cost"): vol.Any(int, float, str),
        vol.Optional("acknowledged_currency", default="EUR"): cv.string,
        vol.Optional("waiting_list", default=False): cv.boolean,
        vol.Required("acknowledged_terms"): cv.boolean,
        vol.Required("confirm"): cv.boolean,
    }
)

CANCEL_BOOKING_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("booking_id"): cv.string,
        vol.Optional("club_name"): cv.string,
        vol.Optional("acknowledged_penalty", default=False): cv.boolean,
        vol.Required("confirm"): cv.boolean,
    }
)


@dataclass(frozen=True)
class BookingMatchResult:
    """Strict result of matching a reservation in Mis reservas."""

    status: Literal["matched", "none", "ambiguous"]
    booking: MemberBooking | None = None
    matches: tuple[MemberBooking, ...] = ()


def release_write_lock(entry_id: str) -> None:
    """Clean up per-entry lock when an entry is removed."""
    _WRITE_LOCKS.pop(entry_id, None)


def _resolve_entry(
    hass: HomeAssistant, entry_id: str | None
) -> PlanetFitnessConfigEntry:
    entries: list[PlanetFitnessConfigEntry] = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if hasattr(e, "runtime_data") and e.runtime_data is not None
    ]
    if not entries:
        raise ServiceValidationError("No active Planet Fitness España integration entry")
    if entry_id:
        match = next((e for e in entries if e.entry_id == entry_id), None)
        if match is None:
            raise ServiceValidationError(f"Unknown config entry_id: {entry_id}")
        return match
    if len(entries) == 1:
        return entries[0]
    raise ServiceValidationError(
        "Multiple Planet Fitness España entries configured; specify entry_id"
    )


def _runtime_zone(runtime: PlanetFitnessRuntimeData) -> str:
    if runtime.club.data and runtime.club.data.detail.zone_id:
        return runtime.club.data.detail.zone_id
    return runtime.cuts.zone_id or DEFAULT_TIMEZONE


def _require_writes_enabled(runtime: PlanetFitnessRuntimeData) -> None:
    if not runtime.is_member_mode:
        raise ServiceValidationError(
            "Booking operations require an authenticated member config entry"
        )
    if not runtime.allow_booking_writes:
        raise ServiceValidationError(
            "Booking writes are disabled by default; enable 'Permitir reservas y "
            "cancelaciones' in the integration options first"
        )


def _write_lock(entry_id: str) -> asyncio.Lock:
    lock = _WRITE_LOCKS.get(entry_id)
    if lock is None:
        lock = asyncio.Lock()
        _WRITE_LOCKS[entry_id] = lock
    return lock


def _validate_acknowledged_price(
    raw_cost: object, raw_currency: object, pricing: PricingInfo
) -> tuple[Decimal, str]:
    """Validate user-acknowledged price and currency strictly against provider pricing."""
    ack_cost = parse_decimal_amount(raw_cost)
    if ack_cost is None:
        raise ServiceValidationError(
            "acknowledged_cost must be a finite non-negative monetary amount"
        )
    ack_currency = parse_currency(raw_currency)
    if ack_currency is None:
        raise ServiceValidationError(
            "acknowledged_currency must be a valid 3-letter ISO currency code (e.g. EUR)"
        )
    if not pricing.is_known or pricing.amount is None or pricing.currency is None:
        raise ServiceValidationError(
            "Provider price is unknown or incomplete; booking is blocked for safety"
        )
    if pricing.currency != ack_currency:
        raise ServiceValidationError(
            f"acknowledged_currency mismatch: expected '{pricing.currency}'"
        )
    if pricing.amount != ack_cost:
        raise ServiceValidationError(
            f"acknowledged_cost mismatch: expected {pricing.amount:.2f} {pricing.currency}"
        )
    return ack_cost, ack_currency


def _extract_provider_booking_id(result: Any) -> str | None:
    if not isinstance(result, dict):
        return None
    for key in ("uuid", "bookingId", "calendarItemId", "id"):
        val = result.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _item_types_compatible(booking_type: str, expected_type: str) -> bool:
    norm_b = normalize_text(booking_type)
    norm_e = normalize_text(expected_type)
    if not norm_b or not norm_e:
        return True
    if norm_b == norm_e:
        return True
    course_aliases = {"course", "course_appointment", "class", "group_course"}
    appt_aliases = {
        "appointment",
        "single_appointment",
        "benefit",
        "single_appointment_benefit",
    }
    if norm_e in course_aliases:
        return norm_b in course_aliases
    if norm_e in appt_aliases:
        return norm_b in appt_aliases
    return False


def _find_matching_booking(
    bookings: Sequence[MemberBooking],
    *,
    booking_id: str | None = None,
    studio_id: int | None = None,
    benefit_id: int | None = None,
    course_id: int | None = None,
    item_type: str | None = None,
    title: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    resource_ids: Sequence[int] | None = None,
    include_canceled: bool = False,
) -> BookingMatchResult:
    """Identify a booking unambiguously using provider IDs and multi-field evidence."""
    active = [
        b
        for b in bookings
        if include_canceled or b.booking_status != BookingStatus.CANCELED
    ]

    # 1. Highest-priority unambiguous match: provider booking_id
    if booking_id:
        id_matches = [
            b
            for b in active
            if b.booking_id == booking_id
            or (b.numeric_id is not None and str(b.numeric_id) == booking_id)
        ]
        if len(id_matches) == 1:
            return BookingMatchResult(
                status="matched", booking=id_matches[0], matches=(id_matches[0],)
            )
        if len(id_matches) > 1:
            return BookingMatchResult(status="ambiguous", matches=tuple(id_matches))

    # 2. Multi-field match (never match on start/end timestamps alone)
    norm_title = normalize_text(title)
    expected_resources = set(resource_ids or ())
    candidates: list[MemberBooking] = []
    evidence_strong: list[MemberBooking] = []

    for booking in active:
        if start is not None and booking.start != start:
            continue
        if end is not None and booking.end != end:
            continue
        if (
            studio_id is not None
            and booking.studio_id is not None
            and booking.studio_id != studio_id
        ):
            continue
        if (
            benefit_id is not None
            and booking.benefit_id is not None
            and booking.benefit_id != benefit_id
        ):
            continue
        if (
            course_id is not None
            and booking.course_id is not None
            and booking.course_id != course_id
        ):
            continue
        if item_type and not _item_types_compatible(booking.item_type, item_type):
            continue
        if (
            expected_resources
            and booking.resource_ids
            and not (expected_resources & set(booking.resource_ids))
        ):
            continue

        # Verify positive identity evidence beyond just timestamps
        has_id_match = (
            (course_id is not None and booking.course_id == course_id)
            or (benefit_id is not None and booking.benefit_id == benefit_id)
        )
        booking_title = normalize_text(booking.title)
        title_matches = bool(norm_title and booking_title and booking_title == norm_title)

        if not has_id_match and norm_title and booking_title and not title_matches:
            # Explicit mismatch in service/class title (e.g. Yoga vs PF Cuts at same hour)
            continue

        candidates.append(booking)
        if has_id_match or title_matches:
            evidence_strong.append(booking)

    if len(evidence_strong) == 1 and len(candidates) == 1:
        return BookingMatchResult(
            status="matched",
            booking=evidence_strong[0],
            matches=(evidence_strong[0],),
        )
    if len(evidence_strong) == 1 and len(candidates) > 1:
        return BookingMatchResult(
            status="matched",
            booking=evidence_strong[0],
            matches=(evidence_strong[0],),
        )
    if candidates:
        # Either >1 matches or matched only by timestamps without strong ID/title evidence
        return BookingMatchResult(status="ambiguous", matches=tuple(candidates))
    return BookingMatchResult(status="none")


def _outcome_from_booking(
    booking: MemberBooking, *, already_exists: bool = False
) -> tuple[BookingOutcome, bool]:
    """Map provider booking status to explicit outcome and confirmed flag."""
    if booking.booking_status == BookingStatus.WAITING_LIST:
        return BookingOutcome.WAITING_LIST, False
    if booking.booking_status == BookingStatus.PENDING:
        return BookingOutcome.PENDING, False
    if booking.booking_status == BookingStatus.CANCELED:
        return BookingOutcome.REJECTED, False
    if booking.booking_status == BookingStatus.UNKNOWN:
        return BookingOutcome.UNKNOWN_RESULT, False
    if already_exists:
        return BookingOutcome.ALREADY_EXISTS, True
    return BookingOutcome.CONFIRMED, True


def _slot_breakdown(avail: BenefitAvailability, zone_id: str) -> dict[str, int]:
    today = datetime.now(parse_zone(zone_id)).date()
    tomorrow = today + timedelta(days=1)
    d7 = today + timedelta(days=6)
    d14 = today + timedelta(days=13)
    return {
        "slots_today": sum(1 for s in avail.slots if s.start.date() == today),
        "slots_tomorrow": sum(1 for s in avail.slots if s.start.date() == tomorrow),
        "slots_next_7d": sum(1 for s in avail.slots if today <= s.start.date() <= d7),
        "slots_next_14d": sum(1 for s in avail.slots if today <= s.start.date() <= d14),
    }


async def async_register_services(hass: HomeAssistant) -> None:
    """Register domain-level Planet Fitness España services once."""
    if hass.services.has_service(DOMAIN, SERVICE_CHECK_AVAILABILITY):
        return

    async def handle_check_availability(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        zone_id = _runtime_zone(runtime)
        horizon_days: int = call.data["horizon_days"]
        use_cached: bool = bool(call.data.get("use_cached", False))
        before_next_booking: bool = bool(call.data.get("before_next_booking", False))

        raw_start = call.data.get("start_date")
        start_day: date | None = None
        if raw_start:
            try:
                start_day = date.fromisoformat(raw_start)
            except ValueError as err:
                raise ServiceValidationError("start_date must be YYYY-MM-DD") from err

        t_from_raw = str(call.data.get("time_from") or DEFAULT_CUTS_TIME_FROM).strip()
        t_to_raw = str(call.data.get("time_to") or DEFAULT_CUTS_TIME_TO).strip()
        t_from = parse_hhmm_strict(t_from_raw)
        t_to = parse_hhmm_strict(t_to_raw)
        if t_from is None or t_to is None or t_from > t_to:
            raise ServiceValidationError(
                "time_from and time_to must be valid HH:MM values with time_from <= time_to"
            )

        benefit_ids = (
            [int(call.data["benefit_id"])]
            if call.data.get("benefit_id") is not None
            else (
                list(runtime.cuts.benefit_ids)
                or sorted((runtime.cuts.data or {}).keys())
            )
        )
        if not benefit_ids:
            try:
                discovered = await runtime.client.async_get_benefits(runtime.studio_id)
            except PlanetFitnessError as err:
                raise HomeAssistantError(f"Error discovering services: {err}") from err
            benefit_ids = [b.benefit_id for b in discovered]

        studio_detail = runtime.club.data.detail if runtime.club.data else None
        req_filter = SlotFilter(
            weekdays=tuple(call.data.get("weekdays") or ALL_WEEKDAYS),
            time_from=t_from_raw,
            time_to=t_to_raw,
        )

        # Optional upper bound before the member's next existing booking
        now_local = datetime.now(parse_zone(zone_id))
        bookings = (
            runtime.bookings.data
            if runtime.bookings is not None and runtime.bookings.data
            else []
        )

        services_out: list[dict[str, Any]] = []
        cached_map = runtime.cuts.data or {}
        for bid in benefit_ids:
            if (
                use_cached
                and start_day is None
                and bid in cached_map
                and cached_map[bid].horizon_days >= horizon_days
            ):
                raw_avail = cached_map[bid]
            else:
                try:
                    raw_avail = await runtime.client.async_get_benefit_availability(
                        runtime.studio_id,
                        bid,
                        horizon_days=horizon_days,
                        studio_detail=studio_detail,
                        start_day=start_day,
                    )
                except PlanetFitnessError as err:
                    raise HomeAssistantError(
                        f"Error checking availability: {err}"
                    ) from err

            avail = _apply_slot_filter(raw_avail, req_filter)
            slots = list(avail.slots)

            cutoff_booking_start: datetime | None = None
            if before_next_booking and bookings:
                future_for_bid = [
                    b.start
                    for b in bookings
                    if b.start > now_local
                    and b.booking_status != BookingStatus.CANCELED
                    and (b.benefit_id == bid or b.item_type.upper() != "COURSE")
                ]
                if future_for_bid:
                    cutoff_booking_start = min(future_for_bid)
                    slots = [s for s in slots if s.start < cutoff_booking_start]

            breakdown = _slot_breakdown(avail, zone_id)
            next_slot = slots[0] if slots else None
            services_out.append(
                {
                    "benefit_id": avail.benefit_id,
                    "service_name": avail.benefit_name,
                    "status": avail.status.value,
                    "available": bool(slots),
                    "slots_count": len(slots),
                    "total_unfiltered_slots": avail.total_unfiltered_slots,
                    **breakdown,
                    "active_filter": avail.active_filter,
                    "before_next_booking_cutoff": (
                        cutoff_booking_start.isoformat()
                        if cutoff_booking_start
                        else None
                    ),
                    "booking_portal_link": avail.booking_url,
                    "pricing": avail.pricing.as_dict(),
                    "cost_amount": avail.cost_amount,
                    "cost_currency": avail.cost_currency,
                    "next_slot": (
                        {
                            "start": next_slot.start.isoformat(),
                            "end": next_slot.end.isoformat(),
                            "raw_start": next_slot.raw_start,
                            "raw_end": next_slot.raw_end,
                        }
                        if next_slot
                        else None
                    ),
                    "slots": [
                        {
                            "start": s.start.isoformat(),
                            "end": s.end.isoformat(),
                            "raw_start": s.raw_start,
                            "raw_end": s.raw_end,
                            "resource_ids": list(s.resource_ids),
                        }
                        for s in slots[:25]
                    ],
                }
            )

        return {
            "club_name": runtime.studio_name,
            "horizon_days": horizon_days,
            "used_cache": use_cached and start_day is None,
            "services": services_out,
        }

    async def handle_list_bookings(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        if not runtime.is_member_mode or runtime.bookings is None:
            raise ServiceValidationError(
                "Listing personal bookings requires an authenticated member entry"
            )
        try:
            bookings = await runtime.client.async_get_bookings(
                zone_id=runtime.bookings.zone_id
            )
        except PlanetFitnessError as err:
            raise HomeAssistantError(f"Error fetching bookings: {err}") from err
        return {
            "club_name": runtime.studio_name,
            "bookings_count": len(bookings),
            "bookings": [
                {
                    "booking_id": b.booking_id,
                    "numeric_id": b.numeric_id,
                    "title": b.title,
                    "item_type": b.item_type,
                    "start": b.start.isoformat(),
                    "end": b.end.isoformat(),
                    "club_name": b.studio_name,
                    "studio_id": b.studio_id,
                    "benefit_id": b.benefit_id,
                    "course_id": b.course_id,
                    "status": b.status,
                    "normalized_status": b.booking_status.value,
                    "cancelable": b.cancelable,
                }
                for b in bookings
            ],
        }

    async def handle_get_club_status(call: ServiceCall) -> ServiceResponse:
        """Return a zero-HTTP cached summary of club hours, occupancy, classes, and cuts."""
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        snap = runtime.club.data
        if snap is None:
            raise HomeAssistantError("Club data has not been loaded yet")

        zone_id = snap.detail.zone_id or _runtime_zone(runtime)
        tz = parse_zone(zone_id)
        now_local = datetime.now(tz)
        hours = build_club_hours(
            snap.detail.opening_hours, snap.detail.closing_periods
        )
        is_open = hours.is_open_at(now_local)
        today_windows = hours.today_windows(now_local.date())
        next_change = hours.next_change(now_local)

        occ = snap.occupancy
        today_name = now_local.strftime("%A").upper()
        historic_today = occ.historic_weekday_hourly.get(today_name, ())
        quietest = find_quietest_hour(historic_today, after_hour=now_local.hour)
        best_window = find_best_window(historic_today, after_hour=now_local.hour)
        comparison = compare_to_historic(
            occ.current_percentage, historic_today, now_local.hour
        )
        upcoming_est = upcoming_expected_hours(historic_today, now_local.hour)
        trend = runtime.club.occupancy_trend

        next_class = next(
            (
                c
                for c in (runtime.courses.data or [])
                if not c.canceled and c.end > now_local
            ),
            None,
        )
        next_booking = (
            next(
                (
                    b
                    for b in (runtime.bookings.data or [])
                    if b.end > now_local
                    and b.booking_status != BookingStatus.CANCELED
                ),
                None,
            )
            if runtime.bookings is not None
            else None
        )

        cuts_summary = [
            {
                "benefit_id": avail.benefit_id,
                "service_name": avail.benefit_name,
                "status": avail.status.value,
                "slots_count": len(avail.slots),
                **_slot_breakdown(avail, zone_id),
                "next_slot": (
                    avail.next_available_slot.start.isoformat()
                    if avail.next_available_slot
                    else None
                ),
                "booking_portal_link": avail.booking_url,
            }
            for avail in (runtime.cuts.data or {}).values()
        ]

        return {
            "club_name": snap.detail.name,
            "timezone": zone_id,
            "is_open": is_open,
            "today_hours": ", ".join(today_windows) if today_windows else "closed",
            "next_hours_change": next_change.isoformat() if next_change else None,
            "occupancy": {
                "revealed": occ.revealed,
                "current_percentage": occ.current_percentage,
                "level": occ.level.value,
                "trend": trend.direction.value if trend and trend.established else None,
                "trend_gradient_per_hour": (
                    trend.gradient_per_hour if trend and trend.established else None
                ),
                "vs_historic": (
                    {
                        "historic_percentage": comparison.historic_percentage,
                        "delta_percentage": comparison.delta_percentage,
                        "status": comparison.status,
                    }
                    if comparison
                    else None
                ),
                "quietest_hour_remaining_today": (
                    {
                        "hour": quietest.hour,
                        "percentage": quietest.percentage,
                        "is_estimate": True,
                    }
                    if quietest
                    else None
                ),
                "best_window_today": (
                    {**best_window, "is_estimate": True} if best_window else None
                ),
                "upcoming_expected_hourly": upcoming_est,
                "historic_days_available": sorted(occ.historic_weekday_hourly.keys()),
            },
            "next_class": (
                {
                    "course_id": next_class.course_id,
                    "name": next_class.name,
                    "start": next_class.start.isoformat(),
                    "end": next_class.end.isoformat(),
                    "booked_participants": next_class.booked_participants,
                    "max_participants": next_class.max_participants,
                }
                if next_class
                else None
            ),
            "next_booking": (
                {
                    "booking_id": next_booking.booking_id,
                    "title": next_booking.title,
                    "start": next_booking.start.isoformat(),
                    "end": next_booking.end.isoformat(),
                    "status": next_booking.booking_status.value,
                }
                if next_booking
                else None
            ),
            "membership": (
                {
                    "plan_name": snap.membership.plan_name,
                    "renewal_date": (
                        snap.membership.renewal_date.isoformat()
                        if snap.membership.renewal_date
                        else None
                    ),
                    "active": snap.membership.active,
                }
                if snap.membership
                else None
            ),
            "cuts_services": cuts_summary,
            "last_successful_update": (
                runtime.club.last_successful_update.isoformat()
                if runtime.club.last_successful_update
                else None
            ),
        }

    async def handle_get_attendance_summary(call: ServiceCall) -> ServiceResponse:
        """Return privacy-preserving attendance statistics for member accounts."""
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        if not runtime.is_member_mode:
            raise ServiceValidationError(
                "Attendance summary requires an authenticated member entry"
            )
        summary = runtime.attendance.data if runtime.attendance is not None else None
        if summary is None:
            try:
                summary = await runtime.client.async_get_attendance_summary(
                    zone_id=_runtime_zone(runtime)
                )
            except PlanetFitnessError as err:
                raise HomeAssistantError(
                    f"Error fetching attendance summary: {err}"
                ) from err
        return {
            "club_name": runtime.studio_name,
            "visits_this_week": summary.visits_this_week,
            "visits_30_days": summary.visits_30_days,
            "visits_year": summary.visits_year,
            "current_week_streak": summary.current_week_streak,
            "last_visit_date": (
                summary.last_visit_date.isoformat()
                if summary.last_visit_date
                else None
            ),
            "days_since_last_visit": summary.days_since_last_visit,
            "checked_at": summary.checked_at.isoformat(),
        }

    async def handle_book_appointment(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)
        zone_id = _runtime_zone(runtime)

        if not call.data["confirm"] or not call.data["acknowledged_terms"]:
            raise ServiceValidationError(
                "Both confirm=true and acknowledged_terms=true are required"
            )
        if normalize_text(call.data["club_name"]) != normalize_text(
            runtime.studio_name
        ):
            raise ServiceValidationError(
                f"club_name mismatch: expected '{runtime.studio_name}'"
            )

        benefit_id = int(call.data["benefit_id"])
        req_start = parse_magicline_datetime(call.data["start_datetime"], zone_id)
        req_end = parse_magicline_datetime(call.data["end_datetime"], zone_id)
        if not req_start or not req_end or req_end <= req_start:
            raise ServiceValidationError("Invalid start_datetime or end_datetime")

        async with _write_lock(entry.entry_id):
            # 1. Re-validate live availability, service name, and strict Decimal pricing
            try:
                avail = await runtime.client.async_get_benefit_availability(
                    runtime.studio_id,
                    benefit_id,
                    horizon_days=7,
                    studio_detail=runtime.club.data.detail if runtime.club.data else None,
                    start_day=req_start.date(),
                )
            except PlanetFitnessError as err:
                raise HomeAssistantError(
                    f"Unable to verify live availability before booking: {err}"
                ) from err

            if normalize_text(call.data["service_name"]) != normalize_text(
                avail.benefit_name
            ):
                raise ServiceValidationError(
                    f"service_name mismatch: expected '{avail.benefit_name}'"
                )

            ack_cost, ack_currency = _validate_acknowledged_price(
                call.data["acknowledged_cost"],
                call.data.get("acknowledged_currency", "EUR"),
                avail.pricing,
            )

            slot = next(
                (
                    s
                    for s in avail.slots
                    if s.start == req_start and s.end == req_end and s.bookable
                ),
                None,
            )
            if slot is None:
                raise ServiceValidationError(
                    "Requested slot is no longer available or not bookable"
                )

            # 2. Prevent duplicate booking using unambiguous multi-field matching
            try:
                existing = await runtime.client.async_get_bookings(zone_id=zone_id)
            except PlanetFitnessError as err:
                raise HomeAssistantError(
                    f"Unable to check existing bookings before writing: {err}"
                ) from err

            dup_match = _find_matching_booking(
                existing,
                studio_id=slot.studio_id,
                benefit_id=benefit_id,
                item_type="APPOINTMENT",
                title=avail.benefit_name,
                start=req_start,
                end=req_end,
                resource_ids=slot.resource_ids,
            )
            if dup_match.status == "matched" and dup_match.booking is not None:
                outcome, confirmed_flag = _outcome_from_booking(
                    dup_match.booking, already_exists=True
                )
                return {
                    "outcome": outcome.value,
                    "confirmed": confirmed_flag,
                    "already_booked": True,
                    "booking_id": dup_match.booking.booking_id,
                    "service_name": avail.benefit_name,
                    "club_name": runtime.studio_name,
                    "start": dup_match.booking.start.isoformat(),
                    "end": dup_match.booking.end.isoformat(),
                    "pricing": {
                        "classification": avail.pricing.classification.value,
                        "amount": f"{ack_cost:.2f}",
                        "currency": ack_currency,
                    },
                }
            if dup_match.status == "ambiguous":
                return {
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "confirmed": False,
                    "already_booked": False,
                    "reason": "ambiguous_existing_bookings",
                    "candidate_booking_ids": [b.booking_id for b in dup_match.matches],
                }

            # 3. Execute non-retried booking and strictly reconcile against Mis reservas
            write_err: Exception | None = None
            provider_result: dict[str, Any] | None = None
            try:
                provider_result = await runtime.client.async_book_single_appointment(
                    studio_id=slot.studio_id,
                    benefit_id=benefit_id,
                    start_datetime=slot.raw_start,
                    end_datetime=slot.raw_end,
                    resource_ids=list(slot.resource_ids),
                )
            except PlanetFitnessError as err:
                write_err = err

            try:
                after = await runtime.client.async_get_bookings(zone_id=zone_id)
            except PlanetFitnessError:
                return {
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "confirmed": False,
                    "already_booked": False,
                    "reason": "reconciliation_communication_error",
                }

            if runtime.bookings is not None:
                await runtime.bookings.async_request_refresh()
            await runtime.cuts.async_request_refresh()

            post_match = _find_matching_booking(
                after,
                booking_id=_extract_provider_booking_id(provider_result),
                studio_id=slot.studio_id,
                benefit_id=benefit_id,
                item_type="APPOINTMENT",
                title=avail.benefit_name,
                start=req_start,
                end=req_end,
                resource_ids=slot.resource_ids,
            )

            if post_match.status == "matched" and post_match.booking is not None:
                booking = post_match.booking
                outcome, confirmed_flag = _outcome_from_booking(booking)
                return {
                    "outcome": outcome.value,
                    "confirmed": confirmed_flag,
                    "already_booked": False,
                    "waiting_list": outcome == BookingOutcome.WAITING_LIST,
                    "booking_id": booking.booking_id,
                    "service_name": avail.benefit_name,
                    "club_name": runtime.studio_name,
                    "start": booking.start.isoformat(),
                    "end": booking.end.isoformat(),
                    "provider_status": booking.status,
                    "pricing": {
                        "classification": avail.pricing.classification.value,
                        "amount": f"{ack_cost:.2f}",
                        "currency": ack_currency,
                    },
                }

            if post_match.status == "ambiguous":
                return {
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "confirmed": False,
                    "already_booked": False,
                    "reason": "ambiguous_reconciliation",
                    "candidate_booking_ids": [b.booking_id for b in post_match.matches],
                }

            return {
                "outcome": BookingOutcome.REJECTED.value,
                "confirmed": False,
                "already_booked": False,
                "reason": str(write_err) if write_err else "not_found_in_bookings",
            }

    async def handle_book_class(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)
        zone_id = _runtime_zone(runtime)

        if not call.data["confirm"] or not call.data["acknowledged_terms"]:
            raise ServiceValidationError(
                "Both confirm=true and acknowledged_terms=true are required"
            )
        if normalize_text(call.data["club_name"]) != normalize_text(
            runtime.studio_name
        ):
            raise ServiceValidationError(
                f"club_name mismatch: expected '{runtime.studio_name}'"
            )

        course_id = int(call.data["course_id"])
        req_start = parse_magicline_datetime(call.data["start_datetime"], zone_id)
        req_end = parse_magicline_datetime(call.data["end_datetime"], zone_id)
        if not req_start or not req_end or req_end <= req_start:
            raise ServiceValidationError("Invalid start_datetime or end_datetime")

        want_waiting_list = bool(call.data.get("waiting_list", False))

        async with _write_lock(entry.entry_id):
            # 1. Re-fetch live class schedule, verify class identity, schedule, capacity & pricing
            try:
                courses = await runtime.client.async_get_courses(
                    runtime.studio_id,
                    start_day=req_start.date(),
                    days=7,
                    zone_id=zone_id,
                )
            except PlanetFitnessError as err:
                raise HomeAssistantError(
                    f"Unable to verify live class schedule before booking: {err}"
                ) from err

            target = next((c for c in courses if c.course_id == course_id), None)
            if target is None or target.canceled:
                raise ServiceValidationError(
                    "Requested class was not found or has been canceled"
                )
            if normalize_text(call.data["class_name"]) != normalize_text(target.name):
                raise ServiceValidationError(
                    f"class_name mismatch: expected '{target.name}'"
                )
            if target.start != req_start or target.end != req_end:
                raise ServiceValidationError(
                    "Class schedule mismatch against live provider timetable"
                )
            if not target.bookable and not (
                want_waiting_list and target.waiting_list_active
            ):
                raise ServiceValidationError(
                    "Requested class is not currently bookable"
                )

            is_full = (
                target.max_participants is not None
                and target.booked_participants is not None
                and target.booked_participants >= target.max_participants
            )
            if is_full and not want_waiting_list:
                raise ServiceValidationError(
                    "Class is full; set waiting_list=true to explicitly request waiting list"
                )
            if want_waiting_list and not target.waiting_list_active:
                raise ServiceValidationError(
                    "Waiting list is not enabled for this class"
                )

            ack_cost, ack_currency = _validate_acknowledged_price(
                call.data["acknowledged_cost"],
                call.data.get("acknowledged_currency", "EUR"),
                target.pricing,
            )

            # 2. Prevent duplicate class booking
            try:
                existing = await runtime.client.async_get_bookings(zone_id=zone_id)
            except PlanetFitnessError as err:
                raise HomeAssistantError(
                    f"Unable to check existing bookings before class write: {err}"
                ) from err

            dup_match = _find_matching_booking(
                existing,
                studio_id=target.studio_id,
                course_id=target.course_id,
                benefit_id=target.benefit_id,
                item_type="COURSE",
                title=target.name,
                start=target.start,
                end=target.end,
            )
            if dup_match.status == "matched" and dup_match.booking is not None:
                outcome, confirmed_flag = _outcome_from_booking(
                    dup_match.booking, already_exists=True
                )
                return {
                    "outcome": outcome.value,
                    "confirmed": confirmed_flag,
                    "already_booked": True,
                    "waiting_list": outcome == BookingOutcome.WAITING_LIST,
                    "booking_id": dup_match.booking.booking_id,
                    "class_name": target.name,
                    "club_name": runtime.studio_name,
                    "start": dup_match.booking.start.isoformat(),
                    "end": dup_match.booking.end.isoformat(),
                    "pricing": {
                        "classification": target.pricing.classification.value,
                        "amount": f"{ack_cost:.2f}",
                        "currency": ack_currency,
                    },
                }
            if dup_match.status == "ambiguous":
                return {
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "confirmed": False,
                    "already_booked": False,
                    "reason": "ambiguous_existing_bookings",
                    "candidate_booking_ids": [b.booking_id for b in dup_match.matches],
                }

            # 3. Execute non-retried booking and reconcile
            write_err: Exception | None = None
            provider_result: dict[str, Any] | None = None
            try:
                provider_result = await runtime.client.async_book_course(
                    course_appointment_id=course_id,
                    waiting_list=want_waiting_list,
                )
            except PlanetFitnessError as err:
                write_err = err

            try:
                after = await runtime.client.async_get_bookings(zone_id=zone_id)
            except PlanetFitnessError:
                return {
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "confirmed": False,
                    "already_booked": False,
                    "waiting_list": False,
                    "reason": "reconciliation_communication_error",
                }

            if runtime.bookings is not None:
                await runtime.bookings.async_request_refresh()
            await runtime.courses.async_request_refresh()

            post_match = _find_matching_booking(
                after,
                booking_id=_extract_provider_booking_id(provider_result),
                studio_id=target.studio_id,
                course_id=target.course_id,
                benefit_id=target.benefit_id,
                item_type="COURSE",
                title=target.name,
                start=target.start,
                end=target.end,
            )

            if post_match.status == "matched" and post_match.booking is not None:
                booking = post_match.booking
                outcome, confirmed_flag = _outcome_from_booking(booking)
                return {
                    "outcome": outcome.value,
                    "confirmed": confirmed_flag,
                    "already_booked": False,
                    "waiting_list": outcome == BookingOutcome.WAITING_LIST,
                    "booking_id": booking.booking_id,
                    "class_name": target.name,
                    "club_name": runtime.studio_name,
                    "start": booking.start.isoformat(),
                    "end": booking.end.isoformat(),
                    "provider_status": booking.status,
                    "pricing": {
                        "classification": target.pricing.classification.value,
                        "amount": f"{ack_cost:.2f}",
                        "currency": ack_currency,
                    },
                }

            if post_match.status == "ambiguous":
                return {
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "confirmed": False,
                    "already_booked": False,
                    "waiting_list": False,
                    "reason": "ambiguous_reconciliation",
                    "candidate_booking_ids": [b.booking_id for b in post_match.matches],
                }

            return {
                "outcome": BookingOutcome.REJECTED.value,
                "confirmed": False,
                "already_booked": False,
                "waiting_list": False,
                "reason": str(write_err) if write_err else "not_found_in_bookings",
            }

    async def handle_cancel_booking(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)
        zone_id = _runtime_zone(runtime)

        if not call.data["confirm"]:
            raise ServiceValidationError("confirm=true is required to cancel a booking")

        booking_id = call.data["booking_id"].strip()
        expected_club = call.data.get("club_name")
        ack_penalty = bool(call.data.get("acknowledged_penalty", False))

        async with _write_lock(entry.entry_id):
            # 1. Verify ownership in Mis reservas
            try:
                bookings = await runtime.client.async_get_bookings(zone_id=zone_id)
            except PlanetFitnessError as err:
                raise HomeAssistantError(
                    f"Unable to verify booking ownership before canceling: {err}"
                ) from err

            target = next((b for b in bookings if b.booking_id == booking_id), None)
            if target is None:
                raise ServiceValidationError(
                    "Booking not found in this member's Mis reservas"
                )
            if (
                expected_club
                and target.studio_name
                and normalize_text(expected_club) != normalize_text(target.studio_name)
            ):
                raise ServiceValidationError(
                    f"club_name mismatch: booking belongs to '{target.studio_name}'"
                )
            if target.cancelable is False:
                raise ServiceValidationError(
                    "Provider marks this booking as non-cancelable"
                )

            # 2. Strictly verify cancellation policy (fail closed on missing numeric_id or unknown policy)
            if target.numeric_id is None:
                raise ServiceValidationError(
                    "Cancellation blocked: provider booking has no numeric_id to verify cancellation policy"
                )

            rule = await runtime.client.async_get_cancellation_rule(
                target.numeric_id, zone_id=zone_id
            )
            if rule.status == CancellationPolicyStatus.ALLOWED:
                pass
            elif rule.status == CancellationPolicyStatus.ALLOWED_WITH_PENALTY:
                if not ack_penalty:
                    raise ServiceValidationError(
                        "Cancellation carries a penalty; set acknowledged_penalty=true to confirm"
                    )
            elif rule.status == CancellationPolicyStatus.DEADLINE_EXPIRED:
                raise ServiceValidationError(
                    "Cancellation deadline has passed for this booking"
                )
            elif rule.status == CancellationPolicyStatus.FORBIDDEN:
                raise ServiceValidationError(
                    "Cancellation is forbidden by club policy for this booking"
                )
            elif rule.status == CancellationPolicyStatus.COMMUNICATION_ERROR:
                raise HomeAssistantError(
                    "Unable to verify cancellation policy due to communication error"
                )
            else:
                raise ServiceValidationError(
                    "Cancellation blocked because provider cancellation policy is unknown or incomplete"
                )

            # 3. Execute non-retried cancellation and verify removal in Mis reservas
            write_err: Exception | None = None
            try:
                await runtime.client.async_cancel_booking(
                    target.booking_id, target.numeric_id
                )
            except PlanetFitnessError as err:
                write_err = err

            try:
                after = await runtime.client.async_get_bookings(zone_id=zone_id)
            except PlanetFitnessError:
                # Never treat a communication error during verification as a confirmed cancel
                return {
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "confirmed": False,
                    "booking_id": booking_id,
                    "title": target.title,
                    "reason": "reconciliation_communication_error",
                }

            still_present = any(b.booking_id == booking_id for b in after)
            if runtime.bookings is not None:
                await runtime.bookings.async_request_refresh()
            await runtime.cuts.async_request_refresh()

            if not still_present:
                return {
                    "outcome": BookingOutcome.CANCELED.value,
                    "confirmed": True,
                    "booking_id": booking_id,
                    "title": target.title,
                    "policy_status": rule.status.value,
                }
            if write_err is not None:
                raise HomeAssistantError(
                    f"Cancellation not confirmed in Mis reservas: {write_err}"
                ) from write_err
            raise HomeAssistantError(
                "Booking is still present in Mis reservas after cancellation attempt"
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_CHECK_AVAILABILITY,
        handle_check_availability,
        schema=CHECK_AVAILABILITY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST_BOOKINGS,
        handle_list_bookings,
        schema=LIST_BOOKINGS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_CLUB_STATUS,
        handle_get_club_status,
        schema=GET_CLUB_STATUS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_ATTENDANCE_SUMMARY,
        handle_get_attendance_summary,
        schema=GET_ATTENDANCE_SUMMARY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_BOOK_APPOINTMENT,
        handle_book_appointment,
        schema=BOOK_APPOINTMENT_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_BOOK_CLASS,
        handle_book_class,
        schema=BOOK_CLASS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CANCEL_BOOKING,
        handle_cancel_booking,
        schema=CANCEL_BOOKING_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )


async def async_unregister_services(hass: HomeAssistant) -> None:
    """Remove domain services when the last config entry is unloaded."""
    for svc in (
        SERVICE_CHECK_AVAILABILITY,
        SERVICE_LIST_BOOKINGS,
        SERVICE_GET_CLUB_STATUS,
        SERVICE_GET_ATTENDANCE_SUMMARY,
        SERVICE_BOOK_APPOINTMENT,
        SERVICE_BOOK_CLASS,
        SERVICE_CANCEL_BOOKING,
    ):
        if hass.services.has_service(DOMAIN, svc):
            hass.services.async_remove(DOMAIN, svc)
