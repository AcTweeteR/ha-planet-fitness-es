"""Services for Planet Fitness España (read queries, watches & strictly guarded bookings)."""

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
    DEFAULT_CONFIRMATION_TTL_SECONDS,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DEFAULT_HORIZON_DAYS,
    DEFAULT_TIMEZONE,
    DOMAIN,
    MAX_CONFIRMATION_TTL_SECONDS,
    MAX_HORIZON_DAYS,
    MIN_HORIZON_DAYS,
    RECONCILE_READ_DELAY_SECONDS,
    RECONCILE_READ_RETRIES,
    SERVICE_BOOK_APPOINTMENT,
    SERVICE_BOOK_CLASS,
    SERVICE_CANCEL_BOOKING,
    SERVICE_CANCEL_WATCH,
    SERVICE_CHECK_AVAILABILITY,
    SERVICE_CREATE_WATCH,
    SERVICE_EXECUTE_CONFIRMED_OPERATION,
    SERVICE_GET_ATTENDANCE_SUMMARY,
    SERVICE_GET_CLUB_STATUS,
    SERVICE_LIST_BOOKINGS,
    SERVICE_LIST_WATCHES,
    SERVICE_PREPARE_OPERATION,
)
from .coordinator import (
    PlanetFitnessConfigEntry,
    PlanetFitnessRuntimeData,
    _apply_slot_filter,
)
from .hours import build_club_hours
from .models import (
    AppointmentSlot,
    BookingOutcome,
    BookingStatus,
    CancellationPolicyStatus,
    CostClassification,
    MemberBooking,
    PricingInfo,
    SlotFilter,
    format_decimal_amount,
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
        vol.Optional("end_date"): cv.string,
        vol.Optional("after_datetime"): cv.string,
        vol.Optional("weekdays"): vol.All(cv.ensure_list, [vol.In(ALL_WEEKDAYS)]),
        vol.Optional("time_from"): cv.string,
        vol.Optional("time_to"): cv.string,
        vol.Optional("use_cached", default=False): cv.boolean,
        vol.Optional("before_next_booking", default=False): cv.boolean,
        vol.Optional("exclude_booked", default=True): cv.boolean,
        vol.Optional("group_consecutive", default=False): cv.boolean,
    }
)

LIST_BOOKINGS_SCHEMA = vol.Schema({vol.Optional("entry_id"): cv.string})
GET_CLUB_STATUS_SCHEMA = vol.Schema({vol.Optional("entry_id"): cv.string})
GET_ATTENDANCE_SUMMARY_SCHEMA = vol.Schema({vol.Optional("entry_id"): cv.string})

BOOK_APPOINTMENT_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("club_name"): cv.string,
        vol.Required("benefit_id"): vol.Coerce(int),
        vol.Required("service_name"): cv.string,
        vol.Required("start_datetime"): cv.string,
        vol.Required("end_datetime"): cv.string,
        vol.Required("acknowledged_cost"): vol.Any(int, float, str),
        vol.Optional("acknowledged_currency"): cv.string,
        vol.Optional("acknowledged_contingent", default=False): cv.boolean,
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
        vol.Optional("acknowledged_currency"): cv.string,
        vol.Optional("acknowledged_contingent", default=False): cv.boolean,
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
        vol.Optional("service_name"): cv.string,
        vol.Optional("start_datetime"): cv.string,
        vol.Optional("acknowledged_penalty", default=False): cv.boolean,
        vol.Optional("acknowledged_penalty_amount"): vol.Any(int, float, str),
        vol.Optional("acknowledged_penalty_currency"): cv.string,
        vol.Required("confirm"): cv.boolean,
    }
)

PREPARE_OPERATION_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("operation_type"): vol.In(
            ("book_appointment", "book_class", "cancel_booking")
        ),
        vol.Required("requester_id"): cv.string,
        vol.Required("chat_id"): cv.string,
        vol.Optional("ttl_seconds", default=DEFAULT_CONFIRMATION_TTL_SECONDS): vol.All(
            vol.Coerce(int), vol.Range(min=30, max=MAX_CONFIRMATION_TTL_SECONDS)
        ),
        vol.Optional("benefit_id"): vol.Coerce(int),
        vol.Optional("service_name"): cv.string,
        vol.Optional("course_id"): vol.Coerce(int),
        vol.Optional("class_name"): cv.string,
        vol.Optional("booking_id"): cv.string,
        vol.Optional("start_datetime"): cv.string,
        vol.Optional("end_datetime"): cv.string,
        vol.Optional("waiting_list", default=False): cv.boolean,
    }
)

EXECUTE_CONFIRMED_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("confirmation_token"): cv.string,
        vol.Required("requester_id"): cv.string,
        vol.Required("chat_id"): cv.string,
        vol.Required("confirm"): cv.boolean,
    }
)

CREATE_WATCH_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Optional("label", default="Búsqueda temporal PF Cuts"): cv.string,
        vol.Optional("benefit_id"): vol.Coerce(int),
        vol.Optional("start_date"): cv.string,
        vol.Required("end_date"): cv.string,
        vol.Optional("weekdays"): vol.All(cv.ensure_list, [vol.In(ALL_WEEKDAYS)]),
        vol.Optional("time_from"): cv.string,
        vol.Optional("time_to"): cv.string,
        vol.Optional("before_next_booking", default=False): cv.boolean,
        vol.Optional("ttl_hours", default=72): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=24 * 28)
        ),
        vol.Optional("requester_id"): cv.string,
        vol.Optional("chat_id"): cv.string,
    }
)

LIST_WATCHES_SCHEMA = vol.Schema({vol.Optional("entry_id"): cv.string})

CANCEL_WATCH_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("watch_id"): cv.string,
    }
)


@dataclass(frozen=True)
class BookingMatchResult:
    """Strict result of matching a reservation in Mis reservas."""

    status: Literal["matched", "none", "ambiguous", "contradictory"]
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
    raw_cost: object,
    raw_currency: object,
    pricing: PricingInfo,
    *,
    acknowledged_contingent: bool = False,
) -> tuple[Decimal, str | None]:
    """Validate user-acknowledged price, currency, and contingent strictly (exact Decimal)."""
    ack_cost = parse_decimal_amount(raw_cost)
    if ack_cost is None:
        raise ServiceValidationError(
            "acknowledged_cost must be a finite non-negative monetary amount"
        )
    ack_currency = parse_currency(raw_currency) if raw_currency is not None else None
    if raw_currency is not None and ack_currency is None:
        raise ServiceValidationError(
            "acknowledged_currency must be a valid supported 3-letter ISO currency code"
        )

    if pricing.classification == CostClassification.NOT_AVAILABLE:
        raise ServiceValidationError(
            "Provider marks this service as not included or unavailable for booking"
        )
    if pricing.classification == CostClassification.CONTINGENT_REQUIRED:
        if not acknowledged_contingent:
            raise ServiceValidationError(
                "Service consumes a limited contingent/voucher; set acknowledged_contingent=true to confirm"
            )
        if ack_cost != Decimal(0):
            raise ServiceValidationError(
                "acknowledged_cost mismatch for contingent-based booking (expected 0.00)"
            )
        return Decimal("0.00"), ack_currency

    if not pricing.is_bookable_cost_known or pricing.amount is None:
        raise ServiceValidationError(
            "Provider price is unknown or incomplete; automatic booking is blocked for safety"
        )

    # Exact Decimal comparison (no lossy rounding!)
    if pricing.amount != ack_cost:
        cur_label = f" {pricing.currency}" if pricing.currency else ""
        raise ServiceValidationError(
            f"acknowledged_cost mismatch: expected {format_decimal_amount(pricing.amount)}{cur_label}"
        )

    # Require explicit acknowledgment when provider specifies a currency (never default EUR for paid items)
    if pricing.currency is not None and ack_currency != pricing.currency:
        raise ServiceValidationError(
            f"acknowledged_currency mismatch: expected '{pricing.currency}'"
        )

    return ack_cost, pricing.currency


def _extract_provider_booking_id(result: Any) -> str | None:
    if not isinstance(result, dict):
        return None
    for key in ("uuid", "bookingId", "calendarItemId", "id"):
        val = result.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _ids_comparable_and_contradictory(
    expected_id: str, booking: MemberBooking
) -> bool:
    """Detect contradictory comparable IDs (numeric vs numeric, or UUID/string vs booking_id)."""
    exp = expected_id.strip()
    if not exp:
        return False
    exp_is_num = exp.isdigit()
    if exp_is_num:
        if booking.numeric_id is not None:
            return str(booking.numeric_id) != exp
        if booking.booking_id.isdigit():
            return booking.booking_id != exp
        # Expected numeric ID vs non-numeric UUID on booking: not directly comparable
        return False
    # Non-numeric expected ID (e.g. UUID) vs non-numeric booking_id
    if not booking.booking_id.isdigit():
        return booking.booking_id != exp
    return False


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
    exclude_booking_ids: set[str] | None = None,
) -> BookingMatchResult:
    """Identify a booking unambiguously; never ignore contradictory IDs or confirm blindly."""
    excluded = exclude_booking_ids or set()
    active = [
        b
        for b in bookings
        if b.booking_id not in excluded
        and (include_canceled or b.booking_status != BookingStatus.CANCELED)
    ]

    # 1. Exact provider booking_id lookup
    clean_bid = booking_id.strip() if isinstance(booking_id, str) and booking_id.strip() else None
    if clean_bid:
        id_matches = [
            b
            for b in active
            if b.booking_id == clean_bid
            or (b.numeric_id is not None and str(b.numeric_id) == clean_bid)
        ]
        if len(id_matches) == 1:
            matched = id_matches[0]
            # Verify non-contradiction across all available identifying fields
            norm_t = normalize_text(title)
            matched_t = normalize_text(matched.title)
            if (
                (start is not None and matched.start != start)
                or (end is not None and matched.end != end)
                or (
                    studio_id is not None
                    and matched.studio_id is not None
                    and matched.studio_id != studio_id
                )
                or (
                    benefit_id is not None
                    and matched.benefit_id is not None
                    and matched.benefit_id != benefit_id
                )
                or (
                    course_id is not None
                    and matched.course_id is not None
                    and matched.course_id != course_id
                )
                or (
                    item_type is not None
                    and not _item_types_compatible(matched.item_type, item_type)
                )
                or (norm_t and matched_t and norm_t != matched_t)
            ):
                return BookingMatchResult(status="contradictory", matches=(matched,))
            return BookingMatchResult(
                status="matched", booking=matched, matches=(matched,)
            )
        if len(id_matches) > 1:
            return BookingMatchResult(status="ambiguous", matches=tuple(id_matches))

    # 2. Multi-field candidate search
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

        has_id_match = (
            (course_id is not None and booking.course_id == course_id)
            or (benefit_id is not None and booking.benefit_id == benefit_id)
        )
        booking_title = normalize_text(booking.title)
        title_matches = bool(norm_title and booking_title and booking_title == norm_title)

        if not has_id_match and norm_title and booking_title and not title_matches:
            continue

        candidates.append(booking)
        if has_id_match or title_matches:
            evidence_strong.append(booking)

    # 3. CRITICAL P0 GUARD: If provider gave an explicit booking_id that did NOT match,
    # NEVER silently confirm a candidate with a contradictory comparable ID!
    if clean_bid:
        if any(_ids_comparable_and_contradictory(clean_bid, b) for b in candidates):
            return BookingMatchResult(
                status="contradictory", matches=tuple(candidates)
            )
        if candidates:
            # Provider returned an explicit ID that did not match any booking's ID:
            # never confirm blindly via secondary fields -> indeterminate!
            return BookingMatchResult(status="ambiguous", matches=tuple(candidates))
        return BookingMatchResult(status="none")

    if len(evidence_strong) == 1 and len(candidates) == 1:
        return BookingMatchResult(
            status="matched",
            booking=evidence_strong[0],
            matches=(evidence_strong[0],),
        )
    if candidates:
        return BookingMatchResult(status="ambiguous", matches=tuple(candidates))
    return BookingMatchResult(status="none")


def _outcome_from_booking(
    booking: MemberBooking, *, already_exists: bool = False
) -> tuple[BookingOutcome, bool]:
    """Map explicit provider booking status to outcome and confirmed flag."""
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


async def _reconcile_after_write(
    runtime: PlanetFitnessRuntimeData,
    *,
    zone_id: str,
    booking_id: str | None,
    studio_id: int | None,
    benefit_id: int | None,
    course_id: int | None,
    item_type: str,
    title: str,
    start: datetime,
    end: datetime,
    resource_ids: Sequence[int] | None,
    exclude_booking_ids: set[str],
) -> tuple[BookingMatchResult | None, bool]:
    """Read-only reconciliation with bounded eventual-consistency retries (never retries writes)."""
    last_match: BookingMatchResult = BookingMatchResult(status="none")
    for attempt in range(RECONCILE_READ_RETRIES + 1):
        try:
            after = await runtime.client.async_get_bookings(zone_id=zone_id)
        except PlanetFitnessError:
            return None, True
        match = _find_matching_booking(
            after,
            booking_id=booking_id,
            studio_id=studio_id,
            benefit_id=benefit_id,
            course_id=course_id,
            item_type=item_type,
            title=title,
            start=start,
            end=end,
            resource_ids=resource_ids,
            exclude_booking_ids=exclude_booking_ids,
        )
        last_match = match
        if match.status != "none":
            return match, False
        if attempt < RECONCILE_READ_RETRIES:
            await asyncio.sleep(RECONCILE_READ_DELAY_SECONDS * (attempt + 1))
    return last_match, False


def _slot_breakdown(slots: Sequence[AppointmentSlot], zone_id: str) -> dict[str, int]:
    today = datetime.now(parse_zone(zone_id)).date()
    tomorrow = today + timedelta(days=1)
    d7 = today + timedelta(days=6)
    d14 = today + timedelta(days=13)
    return {
        "slots_today": sum(1 for s in slots if s.start.date() == today),
        "slots_tomorrow": sum(1 for s in slots if s.start.date() == tomorrow),
        "slots_next_7d": sum(1 for s in slots if today <= s.start.date() <= d7),
        "slots_next_14d": sum(1 for s in slots if today <= s.start.date() <= d14),
    }


def _group_consecutive_slots(slots: Sequence[AppointmentSlot]) -> list[dict[str, Any]]:
    """Collapse back-to-back appointment slots into compact contiguous ranges."""
    if not slots:
        return []
    ordered = sorted(slots, key=lambda s: (s.start, s.end))
    groups: list[list[AppointmentSlot]] = [[ordered[0]]]
    for slot in ordered[1:]:
        prev = groups[-1][-1]
        if slot.start <= prev.end:
            groups[-1].append(slot)
        else:
            groups.append([slot])
    return [
        {
            "date": g[0].start.date().isoformat(),
            "start": g[0].start.isoformat(),
            "end": max(s.end for s in g).isoformat(),
            "slots_count": len(g),
        }
        for g in groups
    ]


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
        exclude_booked: bool = bool(call.data.get("exclude_booked", True))
        group_consecutive: bool = bool(call.data.get("group_consecutive", False))

        raw_start = call.data.get("start_date")
        start_day: date | None = None
        if raw_start:
            try:
                start_day = date.fromisoformat(raw_start)
            except ValueError as err:
                raise ServiceValidationError("start_date must be YYYY-MM-DD") from err

        raw_end = call.data.get("end_date")
        end_day: date | None = None
        if raw_end:
            try:
                end_day = date.fromisoformat(raw_end)
            except ValueError as err:
                raise ServiceValidationError("end_date must be YYYY-MM-DD") from err
            if start_day and end_day < start_day:
                raise ServiceValidationError("end_date must be >= start_date")

        after_dt: datetime | None = None
        if call.data.get("after_datetime"):
            after_dt = parse_magicline_datetime(call.data["after_datetime"], zone_id)
            if after_dt is None:
                raise ServiceValidationError("Invalid after_datetime format")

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

        now_local = datetime.now(parse_zone(zone_id))
        bookings = (
            runtime.bookings.data
            if runtime.bookings is not None and runtime.bookings.data
            else []
        )
        active_bookings = [
            b for b in bookings if b.booking_status != BookingStatus.CANCELED
        ]

        services_out: list[dict[str, Any]] = []
        cached_map = runtime.cuts.raw_data or runtime.cuts.data or {}
        effective_horizon = horizon_days
        if start_day and end_day:
            effective_horizon = min(
                MAX_HORIZON_DAYS, max(1, (end_day - start_day).days + 1)
            )

        for bid in benefit_ids:
            if (
                use_cached
                and start_day is None
                and bid in cached_map
                and cached_map[bid].horizon_days >= effective_horizon
            ):
                raw_avail = cached_map[bid]
            else:
                try:
                    raw_avail = await runtime.client.async_get_benefit_availability(
                        runtime.studio_id,
                        bid,
                        horizon_days=effective_horizon,
                        studio_detail=studio_detail,
                        start_day=start_day,
                    )
                except PlanetFitnessError as err:
                    raise HomeAssistantError(
                        f"Error checking availability: {err}"
                    ) from err

            avail = _apply_slot_filter(raw_avail, req_filter)
            slots = list(avail.slots)

            if end_day is not None:
                slots = [s for s in slots if s.start.date() <= end_day]
            if after_dt is not None:
                slots = [s for s in slots if s.start > after_dt]
            if exclude_booked and active_bookings:
                slots = [
                    s
                    for s in slots
                    if not any(
                        b.start < s.end and b.end > s.start for b in active_bookings
                    )
                ]

            cutoff_booking_start: datetime | None = None
            if before_next_booking and active_bookings:
                future_for_bid = [
                    b.start
                    for b in active_bookings
                    if b.start > now_local
                    and (b.benefit_id == bid or b.item_type.upper() != "COURSE")
                ]
                if future_for_bid:
                    cutoff_booking_start = min(future_for_bid)
                    slots = [s for s in slots if s.start < cutoff_booking_start]

            breakdown = _slot_breakdown(slots, zone_id)
            next_slot = slots[0] if slots else None
            last_of_first_day: AppointmentSlot | None = None
            if next_slot is not None:
                first_d = next_slot.start.date()
                same_day = [s for s in slots if s.start.date() == first_d]
                last_of_first_day = same_day[-1] if same_day else None

            svc_entry: dict[str, Any] = {
                "benefit_id": avail.benefit_id,
                "service_name": avail.benefit_name,
                "status": avail.status.value,
                "available": bool(slots),
                "slots_count": len(slots),
                "total_unfiltered_slots": avail.total_unfiltered_slots,
                **breakdown,
                "active_filter": avail.active_filter,
                "before_next_booking_cutoff": (
                    cutoff_booking_start.isoformat() if cutoff_booking_start else None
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
                "last_slot_of_first_day": (
                    {
                        "start": last_of_first_day.start.isoformat(),
                        "end": last_of_first_day.end.isoformat(),
                    }
                    if last_of_first_day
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
            if group_consecutive:
                svc_entry["consecutive_ranges"] = _group_consecutive_slots(slots)
            services_out.append(svc_entry)

        return {
            "club_name": runtime.studio_name,
            "horizon_days": effective_horizon,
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
            "truncated": runtime.client.last_bookings_truncated,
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
        special_info = hours.special_hours_info(now_local.date())
        next_change = hours.next_change(now_local)

        occ = snap.occupancy
        today_name = now_local.strftime("%A").upper()
        tomorrow_name = (now_local + timedelta(days=1)).strftime("%A").upper()
        historic_today = occ.historic_weekday_hourly.get(today_name, ())
        historic_tomorrow = occ.historic_weekday_hourly.get(tomorrow_name, ())
        quietest = find_quietest_hour(historic_today, after_hour=now_local.hour)
        best_1h = find_best_window(
            historic_today, after_hour=now_local.hour, window_hours=1
        )
        best_2h = find_best_window(
            historic_today, after_hour=now_local.hour, window_hours=2
        )
        best_tomorrow = find_best_window(historic_tomorrow, window_hours=2)
        comparison = compare_to_historic(
            occ.current_percentage, historic_today, now_local.hour
        )
        upcoming_est = upcoming_expected_hours(historic_today, now_local.hour)
        trend = runtime.club.occupancy_trend

        upcoming_classes = [
            c
            for c in (runtime.courses.data or [])
            if not c.canceled and c.end > now_local
        ]
        next_class = upcoming_classes[0] if upcoming_classes else None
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
                **_slot_breakdown(avail.slots, zone_id),
                "next_slot": (
                    avail.next_available_slot.start.isoformat()
                    if avail.next_available_slot
                    else None
                ),
                "pricing": avail.pricing.as_dict(),
                "booking_portal_link": avail.booking_url,
            }
            for avail in (runtime.cuts.data or {}).values()
        ]

        return {
            "club_name": snap.detail.name,
            "timezone": zone_id,
            "is_open": is_open,
            "today_hours": ", ".join(today_windows) if today_windows else "closed",
            "special_hours_today": special_info["is_special"],
            "special_hours_reason": special_info["reason"],
            "next_hours_change": next_change.isoformat() if next_change else None,
            "occupancy": {
                "revealed": occ.revealed,
                "current_percentage": occ.current_percentage,
                "active_checkins": occ.active_checkins,
                "level": occ.level.value,
                "low_limit_percent": occ.low_limit,
                "normal_limit_percent": occ.normal_limit,
                "last_measurement_at": (
                    runtime.club.last_occupancy_measurement_at.isoformat()
                    if runtime.club.last_occupancy_measurement_at
                    else None
                ),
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
                "best_1h_window_today": (
                    {**best_1h, "is_estimate": True} if best_1h else None
                ),
                "best_window_today": (
                    {**best_2h, "is_estimate": True} if best_2h else None
                ),
                "best_window_tomorrow": (
                    {**best_tomorrow, "is_estimate": True} if best_tomorrow else None
                ),
                "upcoming_expected_hourly": upcoming_est,
                "observed_today_hourly": [
                    {
                        "hour": h.hour,
                        "percentage": h.percentage,
                        "current": h.is_current,
                    }
                    for h in occ.today_hourly
                    if h.observed
                ],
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
                    "waiting_list_active": next_class.waiting_list_active,
                    "pricing": next_class.pricing.as_dict(),
                }
                if next_class
                else None
            ),
            "upcoming_classes": [
                {
                    "course_id": c.course_id,
                    "name": c.name,
                    "start": c.start.isoformat(),
                    "end": c.end.isoformat(),
                    "booked_participants": c.booked_participants,
                    "max_participants": c.max_participants,
                    "waiting_list_active": c.waiting_list_active,
                    "pricing": c.pricing.as_dict(),
                }
                for c in upcoming_classes[:12]
            ],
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

    async def _do_book_appointment(
        entry: PlanetFitnessConfigEntry, data: dict[str, Any]
    ) -> dict[str, Any]:
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)
        zone_id = _runtime_zone(runtime)

        if not data["confirm"] or not data["acknowledged_terms"]:
            raise ServiceValidationError(
                "Both confirm=true and acknowledged_terms=true are required"
            )
        if normalize_text(data["club_name"]) != normalize_text(runtime.studio_name):
            raise ServiceValidationError(
                f"club_name mismatch: expected '{runtime.studio_name}'"
            )

        benefit_id = int(data["benefit_id"])
        req_start = parse_magicline_datetime(data["start_datetime"], zone_id)
        req_end = parse_magicline_datetime(data["end_datetime"], zone_id)
        if not req_start or not req_end or req_end <= req_start:
            raise ServiceValidationError("Invalid start_datetime or end_datetime")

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

        if normalize_text(data["service_name"]) != normalize_text(avail.benefit_name):
            raise ServiceValidationError(
                f"service_name mismatch: expected '{avail.benefit_name}'"
            )

        ack_cost, ack_currency = _validate_acknowledged_price(
            data["acknowledged_cost"],
            data.get("acknowledged_currency"),
            avail.pricing,
            acknowledged_contingent=bool(data.get("acknowledged_contingent", False)),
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

        # 2. Prevent duplicate booking & record pre-existing IDs before POST
        try:
            existing = await runtime.client.async_get_bookings(zone_id=zone_id)
        except PlanetFitnessError as err:
            raise HomeAssistantError(
                f"Unable to check existing bookings before writing: {err}"
            ) from err

        pre_existing_ids = {b.booking_id for b in existing}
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
                    "amount": format_decimal_amount(ack_cost),
                    "currency": ack_currency,
                },
            }
        if dup_match.status in ("ambiguous", "contradictory"):
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "reason": f"{dup_match.status}_existing_bookings",
                "candidate_booking_ids": [b.booking_id for b in dup_match.matches],
            }

        # 3. Execute non-retried booking and reconcile with eventual consistency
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

        post_match, comm_err = await _reconcile_after_write(
            runtime,
            zone_id=zone_id,
            booking_id=_extract_provider_booking_id(provider_result),
            studio_id=slot.studio_id,
            benefit_id=benefit_id,
            course_id=None,
            item_type="APPOINTMENT",
            title=avail.benefit_name,
            start=req_start,
            end=req_end,
            resource_ids=slot.resource_ids,
            exclude_booking_ids=pre_existing_ids,
        )
        if comm_err or post_match is None:
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "reason": "reconciliation_communication_error",
            }

        if runtime.bookings is not None:
            await runtime.bookings.async_request_refresh()
        await runtime.cuts.async_request_refresh()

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
                    "amount": format_decimal_amount(ack_cost),
                    "currency": ack_currency,
                },
            }

        if post_match.status == "contradictory":
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "reason": "contradictory_booking_id",
                "candidate_booking_ids": [b.booking_id for b in post_match.matches],
            }

        if post_match.status == "ambiguous":
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "reason": "ambiguous_reconciliation",
                "candidate_booking_ids": [b.booking_id for b in post_match.matches],
            }

        if getattr(runtime.client, "last_bookings_truncated", False) is True:
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "reason": "partial_bookings_list",
            }

        return {
            "outcome": BookingOutcome.REJECTED.value,
            "confirmed": False,
            "already_booked": False,
            "reason": str(write_err) if write_err else "not_found_in_bookings",
        }

    async def _do_book_class(
        entry: PlanetFitnessConfigEntry, data: dict[str, Any]
    ) -> dict[str, Any]:
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)
        zone_id = _runtime_zone(runtime)

        if not data["confirm"] or not data["acknowledged_terms"]:
            raise ServiceValidationError(
                "Both confirm=true and acknowledged_terms=true are required"
            )
        if normalize_text(data["club_name"]) != normalize_text(runtime.studio_name):
            raise ServiceValidationError(
                f"club_name mismatch: expected '{runtime.studio_name}'"
            )

        course_id = int(data["course_id"])
        req_start = parse_magicline_datetime(data["start_datetime"], zone_id)
        req_end = parse_magicline_datetime(data["end_datetime"], zone_id)
        if not req_start or not req_end or req_end <= req_start:
            raise ServiceValidationError("Invalid start_datetime or end_datetime")

        want_waiting_list = bool(data.get("waiting_list", False))

        # 1. Re-fetch live class schedule and verify identity, schedule, capacity & pricing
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

        # Support multi-slot courses sharing course_id by matching schedule first
        target = next(
            (
                c
                for c in courses
                if c.course_id == course_id
                and c.start == req_start
                and c.end == req_end
            ),
            None,
        ) or next((c for c in courses if c.course_id == course_id), None)
        if target is None or target.canceled:
            raise ServiceValidationError(
                "Requested class was not found or has been canceled"
            )
        if normalize_text(data["class_name"]) != normalize_text(target.name):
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
            raise ServiceValidationError("Requested class is not currently bookable")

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
            raise ServiceValidationError("Waiting list is not enabled for this class")

        ack_cost, ack_currency = _validate_acknowledged_price(
            data["acknowledged_cost"],
            data.get("acknowledged_currency"),
            target.pricing,
            acknowledged_contingent=bool(data.get("acknowledged_contingent", False)),
        )

        # 2. Prevent duplicate class booking & capture pre-existing IDs
        try:
            existing = await runtime.client.async_get_bookings(zone_id=zone_id)
        except PlanetFitnessError as err:
            raise HomeAssistantError(
                f"Unable to check existing bookings before class write: {err}"
            ) from err

        pre_existing_ids = {b.booking_id for b in existing}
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
                    "amount": format_decimal_amount(ack_cost),
                    "currency": ack_currency,
                },
            }
        if dup_match.status in ("ambiguous", "contradictory"):
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "waiting_list": False,
                "reason": f"{dup_match.status}_existing_bookings",
                "candidate_booking_ids": [b.booking_id for b in dup_match.matches],
            }

        # 3. Execute non-retried class booking and reconcile
        write_err: Exception | None = None
        provider_result: dict[str, Any] | None = None
        try:
            provider_result = await runtime.client.async_book_course(
                course_appointment_id=course_id,
                waiting_list=want_waiting_list,
            )
        except PlanetFitnessError as err:
            write_err = err

        post_match, comm_err = await _reconcile_after_write(
            runtime,
            zone_id=zone_id,
            booking_id=_extract_provider_booking_id(provider_result),
            studio_id=target.studio_id,
            benefit_id=target.benefit_id,
            course_id=target.course_id,
            item_type="COURSE",
            title=target.name,
            start=target.start,
            end=target.end,
            resource_ids=None,
            exclude_booking_ids=pre_existing_ids,
        )
        if comm_err or post_match is None:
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
                    "amount": format_decimal_amount(ack_cost),
                    "currency": ack_currency,
                },
            }

        if post_match.status == "contradictory":
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "waiting_list": False,
                "reason": "contradictory_booking_id",
                "candidate_booking_ids": [b.booking_id for b in post_match.matches],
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

        if getattr(runtime.client, "last_bookings_truncated", False) is True:
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "waiting_list": False,
                "reason": "partial_bookings_list",
            }

        return {
            "outcome": BookingOutcome.REJECTED.value,
            "confirmed": False,
            "already_booked": False,
            "waiting_list": False,
            "reason": str(write_err) if write_err else "not_found_in_bookings",
        }

    async def _do_cancel_booking(
        entry: PlanetFitnessConfigEntry, data: dict[str, Any]
    ) -> dict[str, Any]:
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)
        zone_id = _runtime_zone(runtime)

        if not data["confirm"]:
            raise ServiceValidationError("confirm=true is required to cancel a booking")

        booking_id = str(data["booking_id"]).strip()
        expected_club = data.get("club_name")
        expected_service = data.get("service_name")
        expected_start_raw = data.get("start_datetime")
        ack_penalty = bool(data.get("acknowledged_penalty", False))

        # 1. Verify ownership, club, service, schedule, and booking state in Mis reservas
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
        if target.booking_status in (BookingStatus.CANCELED, BookingStatus.UNKNOWN):
            raise ServiceValidationError(
                f"Cannot cancel booking with status '{target.booking_status.value}'"
            )
        if (
            expected_club
            and target.studio_name
            and normalize_text(expected_club) != normalize_text(target.studio_name)
        ):
            raise ServiceValidationError(
                f"club_name mismatch: booking belongs to '{target.studio_name}'"
            )
        if expected_service and normalize_text(expected_service) != normalize_text(
            target.title
        ):
            raise ServiceValidationError(
                f"service_name mismatch: expected '{target.title}'"
            )
        if expected_start_raw:
            exp_dt = parse_magicline_datetime(expected_start_raw, zone_id)
            if exp_dt is None or exp_dt != target.start:
                raise ServiceValidationError(
                    "start_datetime mismatch against active booking"
                )
        if target.cancelable is False:
            raise ServiceValidationError(
                "Provider marks this booking as non-cancelable"
            )

        # 2. Strictly verify cancellation policy (fail closed!)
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
                    f"Cancellation carries a penalty of "
                    f"{format_decimal_amount(rule.penalty_amount)} {rule.penalty_currency}; "
                    f"set acknowledged_penalty=true with exact amount and currency"
                )
            if rule.penalty_amount is None or rule.penalty_currency is None:
                raise ServiceValidationError(
                    "Cancellation blocked because penalty amount or currency is unknown"
                )
            ack_amt = parse_decimal_amount(data.get("acknowledged_penalty_amount"))
            ack_cur = parse_currency(data.get("acknowledged_penalty_currency"))
            if ack_amt != rule.penalty_amount or ack_cur != rule.penalty_currency:
                raise ServiceValidationError(
                    f"Penalty mismatch: expected {format_decimal_amount(rule.penalty_amount)} "
                    f"{rule.penalty_currency}"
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
        elif rule.status == CancellationPolicyStatus.INCOMPLETE_INFO:
            raise ServiceValidationError(
                f"Cancellation blocked: incomplete provider policy ({rule.reason})"
            )
        else:
            raise ServiceValidationError(
                "Cancellation blocked because provider cancellation policy is unknown"
            )

        # 3. Execute non-retried cancellation and verify removal (guard against partial lists)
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
            if getattr(runtime.client, "last_bookings_truncated", False) is True:
                return {
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "confirmed": False,
                    "booking_id": booking_id,
                    "title": target.title,
                    "reason": "partial_bookings_list",
                }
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

    async def handle_book_appointment(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        async with _write_lock(entry.entry_id):
            return await _do_book_appointment(entry, dict(call.data))

    async def handle_book_class(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        async with _write_lock(entry.entry_id):
            return await _do_book_class(entry, dict(call.data))

    async def handle_cancel_booking(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        async with _write_lock(entry.entry_id):
            return await _do_cancel_booking(entry, dict(call.data))

    async def handle_prepare_operation(call: ServiceCall) -> ServiceResponse:
        """Prepare a single-use, requester- and chat-bound confirmation token (zero writes)."""
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)
        zone_id = _runtime_zone(runtime)

        op_type: str = call.data["operation_type"]
        requester_id: str = call.data["requester_id"].strip()
        chat_id: str = call.data["chat_id"].strip()
        ttl_seconds: int = int(call.data["ttl_seconds"])
        if not requester_id or not chat_id:
            raise ServiceValidationError("requester_id and chat_id are required")

        if op_type == "book_appointment":
            if not call.data.get("benefit_id") or not call.data.get("start_datetime") or not call.data.get("end_datetime"):
                raise ServiceValidationError(
                    "benefit_id, start_datetime, and end_datetime are required"
                )
            bid = int(call.data["benefit_id"])
            req_start = parse_magicline_datetime(call.data["start_datetime"], zone_id)
            req_end = parse_magicline_datetime(call.data["end_datetime"], zone_id)
            if not req_start or not req_end:
                raise ServiceValidationError("Invalid start_datetime or end_datetime")
            try:
                avail = await runtime.client.async_get_benefit_availability(
                    runtime.studio_id,
                    bid,
                    horizon_days=7,
                    studio_detail=runtime.club.data.detail if runtime.club.data else None,
                    start_day=req_start.date(),
                )
            except PlanetFitnessError as err:
                raise HomeAssistantError(f"Error verifying slot: {err}") from err
            if not avail.pricing.is_bookable_cost_known:
                raise ServiceValidationError(
                    "Cannot prepare booking: provider price is unknown or service unavailable"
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
                raise ServiceValidationError("Requested slot is not available")
            cost_str = (
                "incluida en tu membresía (0.00)"
                if avail.pricing.classification == CostClassification.INCLUDED_IN_MEMBERSHIP
                else (
                    "gratuita (0.00)"
                    if avail.pricing.classification == CostClassification.FREE
                    else f"{format_decimal_amount(avail.pricing.amount)} {avail.pricing.currency}"
                )
            )
            cont_note = (
                " [consume prestación/cupo de membresía]"
                if avail.pricing.consumes_contingent
                else ""
            )
            params = {
                "club_name": runtime.studio_name,
                "benefit_id": bid,
                "service_name": avail.benefit_name,
                "start_datetime": slot.raw_start,
                "end_datetime": slot.raw_end,
                "acknowledged_cost": format_decimal_amount(avail.pricing.amount) or "0.00",
                "acknowledged_currency": avail.pricing.currency,
                "acknowledged_contingent": avail.pricing.consumes_contingent,
                "acknowledged_terms": True,
                "confirm": True,
            }
            summary = (
                f"Cita de {avail.benefit_name} el {slot.start.strftime('%d/%m/%Y %H:%M')} "
                f"({avail.duration_minutes or 20} min) en {runtime.studio_name}, {cost_str}{cont_note}."
            )
        elif op_type == "book_class":
            if not call.data.get("course_id") or not call.data.get("start_datetime") or not call.data.get("end_datetime"):
                raise ServiceValidationError(
                    "course_id, start_datetime, and end_datetime are required"
                )
            cid = int(call.data["course_id"])
            req_start = parse_magicline_datetime(call.data["start_datetime"], zone_id)
            req_end = parse_magicline_datetime(call.data["end_datetime"], zone_id)
            if not req_start or not req_end:
                raise ServiceValidationError("Invalid start_datetime or end_datetime")
            try:
                courses = await runtime.client.async_get_courses(
                    runtime.studio_id, start_day=req_start.date(), days=7, zone_id=zone_id
                )
            except PlanetFitnessError as err:
                raise HomeAssistantError(f"Error verifying class: {err}") from err
            target = next(
                (
                    c
                    for c in courses
                    if c.course_id == cid
                    and c.start == req_start
                    and c.end == req_end
                ),
                None,
            )
            if target is None or target.canceled:
                raise ServiceValidationError("Class not found or schedule changed")
            if not target.pricing.is_bookable_cost_known:
                raise ServiceValidationError(
                    "Cannot prepare class booking: provider price is unknown"
                )
            want_wl = bool(call.data.get("waiting_list", False))
            cont_note = (
                " [consume prestación/cupo de membresía]"
                if target.pricing.consumes_contingent
                else ""
            )
            params = {
                "club_name": runtime.studio_name,
                "course_id": cid,
                "class_name": target.name,
                "start_datetime": target.start.isoformat(),
                "end_datetime": target.end.isoformat(),
                "acknowledged_cost": format_decimal_amount(target.pricing.amount) or "0.00",
                "acknowledged_currency": target.pricing.currency,
                "acknowledged_contingent": target.pricing.consumes_contingent,
                "waiting_list": want_wl,
                "acknowledged_terms": True,
                "confirm": True,
            }
            wl_text = " (lista de espera)" if want_wl else ""
            summary = (
                f"Clase {target.name}{wl_text} el {target.start.strftime('%d/%m/%Y %H:%M')} "
                f"en {runtime.studio_name}{cont_note}."
            )
        else:
            bid_str = str(call.data.get("booking_id") or "").strip()
            if not bid_str:
                raise ServiceValidationError("booking_id is required to prepare cancellation")
            try:
                bookings = await runtime.client.async_get_bookings(zone_id=zone_id)
            except PlanetFitnessError as err:
                raise HomeAssistantError(f"Error verifying booking: {err}") from err
            target_b = next((b for b in bookings if b.booking_id == bid_str), None)
            if target_b is None or target_b.numeric_id is None:
                raise ServiceValidationError("Booking not found or missing numeric_id")
            rule = await runtime.client.async_get_cancellation_rule(
                target_b.numeric_id, zone_id=zone_id
            )
            if not rule.can_cancel:
                raise ServiceValidationError(
                    f"Booking cannot be canceled ({rule.status.value})"
                )
            params = {
                "booking_id": target_b.booking_id,
                "club_name": target_b.studio_name or runtime.studio_name,
                "service_name": target_b.title,
                "start_datetime": target_b.start.isoformat(),
                "acknowledged_penalty": rule.has_penalty,
                "acknowledged_penalty_amount": format_decimal_amount(rule.penalty_amount),
                "acknowledged_penalty_currency": rule.penalty_currency,
                "confirm": True,
            }
            pen_text = (
                f" con penalización de {format_decimal_amount(rule.penalty_amount)} {rule.penalty_currency}"
                if rule.has_penalty
                else " sin penalización"
            )
            summary = (
                f"Cancelar {target_b.title} el {target_b.start.strftime('%d/%m/%Y %H:%M')}"
                f"{pen_text}."
            )

        pending = runtime.confirmations.create(
            entry_id=entry.entry_id,
            operation_type=op_type,
            requester_id=requester_id,
            chat_id=chat_id,
            summary=summary,
            params=params,
            ttl_seconds=ttl_seconds,
        )
        return {
            "confirmation_token": pending.token,
            "operation_type": pending.operation_type,
            "requester_id": pending.requester_id,
            "chat_id": pending.chat_id,
            "expires_at": pending.expires_at.isoformat(),
            "summary": pending.summary,
            "details": pending.params,
        }

    async def handle_execute_confirmed_operation(call: ServiceCall) -> ServiceResponse:
        """Consume a single-use token (requester+chat bound), re-validate live, and execute."""
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)

        if not call.data["confirm"]:
            raise ServiceValidationError("confirm=true is required")

        async with _write_lock(entry.entry_id):
            pending, err_code = runtime.confirmations.consume(
                token=call.data["confirmation_token"],
                requester_id=call.data["requester_id"],
                chat_id=call.data["chat_id"],
                entry_id=entry.entry_id,
            )
            if err_code is not None or pending is None:
                raise ServiceValidationError(
                    f"Confirmation rejected ({err_code}); prepare a new confirmation"
                )

            if pending.operation_type == "book_appointment":
                return await _do_book_appointment(entry, pending.params)
            if pending.operation_type == "book_class":
                return await _do_book_class(entry, pending.params)
            return await _do_cancel_booking(entry, pending.params)

    async def handle_create_watch(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        zone_id = _runtime_zone(runtime)
        today = datetime.now(parse_zone(zone_id)).date()

        raw_start = call.data.get("start_date")
        start_d = today
        if raw_start:
            try:
                start_d = date.fromisoformat(raw_start)
            except ValueError as err:
                raise ServiceValidationError("start_date must be YYYY-MM-DD") from err
        try:
            end_d = date.fromisoformat(call.data["end_date"])
        except ValueError as err:
            raise ServiceValidationError("end_date must be YYYY-MM-DD") from err
        if end_d < start_d:
            raise ServiceValidationError("end_date must be >= start_date")

        t_from_raw = str(call.data.get("time_from") or DEFAULT_CUTS_TIME_FROM).strip()
        t_to_raw = str(call.data.get("time_to") or DEFAULT_CUTS_TIME_TO).strip()
        t_from = parse_hhmm_strict(t_from_raw)
        t_to = parse_hhmm_strict(t_to_raw)
        if t_from is None or t_to is None or t_from > t_to:
            raise ServiceValidationError("Invalid time_from/time_to range")

        try:
            watch = await runtime.watches.async_create(
                label=str(call.data["label"]),
                benefit_id=(
                    int(call.data["benefit_id"])
                    if call.data.get("benefit_id") is not None
                    else None
                ),
                start_date=start_d,
                end_date=end_d,
                weekdays=tuple(call.data.get("weekdays") or ALL_WEEKDAYS),
                time_from=t_from_raw,
                time_to=t_to_raw,
                before_next_booking=bool(call.data.get("before_next_booking", False)),
                ttl_hours=int(call.data["ttl_hours"]),
                requester_id=call.data.get("requester_id"),
                chat_id=call.data.get("chat_id"),
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        return watch.as_dict()

    async def handle_list_watches(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        watches = await entry.runtime_data.watches.async_list()
        return {"watches_count": len(watches), "watches": watches}

    async def handle_cancel_watch(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        removed = await entry.runtime_data.watches.async_cancel(call.data["watch_id"])
        if not removed:
            raise ServiceValidationError(f"Unknown watch_id: {call.data['watch_id']}")
        return {"canceled": True, "watch_id": call.data["watch_id"]}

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
    hass.services.async_register(
        DOMAIN,
        SERVICE_PREPARE_OPERATION,
        handle_prepare_operation,
        schema=PREPARE_OPERATION_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_EXECUTE_CONFIRMED_OPERATION,
        handle_execute_confirmed_operation,
        schema=EXECUTE_CONFIRMED_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CREATE_WATCH,
        handle_create_watch,
        schema=CREATE_WATCH_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST_WATCHES,
        handle_list_watches,
        schema=LIST_WATCHES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CANCEL_WATCH,
        handle_cancel_watch,
        schema=CANCEL_WATCH_SCHEMA,
        supports_response=SupportsResponse.ONLY,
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
        SERVICE_PREPARE_OPERATION,
        SERVICE_EXECUTE_CONFIRMED_OPERATION,
        SERVICE_CREATE_WATCH,
        SERVICE_LIST_WATCHES,
        SERVICE_CANCEL_WATCH,
    ):
        if hass.services.has_service(DOMAIN, svc):
            hass.services.async_remove(DOMAIN, svc)
