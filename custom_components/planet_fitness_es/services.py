"""Services for Planet Fitness España (read queries, watches & strictly guarded bookings)."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from functools import wraps
from typing import Any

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
    EVENT_WATCH_CREATED,
    EVENT_WATCH_UPDATED,
    MAX_CONFIRMATION_TTL_SECONDS,
    MAX_HORIZON_DAYS,
    MAX_WATCH_HORIZON_DAYS,
    MIN_HORIZON_DAYS,
    RECONCILE_READ_DELAY_SECONDS,
    RECONCILE_READ_RETRIES,
    SERVICE_ACKNOWLEDGE_NOTIFICATION,
    SERVICE_AUTHORIZE_AUTO_BOOKING,
    SERVICE_BOOK_APPOINTMENT,
    SERVICE_BOOK_CLASS,
    SERVICE_CANCEL_ALL_WATCHES,
    SERVICE_CANCEL_BOOKING,
    SERVICE_CANCEL_WATCH,
    SERVICE_CHECK_AVAILABILITY,
    SERVICE_CREATE_WATCH,
    SERVICE_EXECUTE_CONFIRMED_OPERATION,
    SERVICE_GET_ATTENDANCE_SUMMARY,
    SERVICE_GET_CLUB_STATUS,
    SERVICE_GET_WATCH,
    SERVICE_GET_WATCH_HISTORY,
    SERVICE_GET_WATCH_MATCHES,
    SERVICE_HANDLE_REPLY,
    SERVICE_LIST_BOOKINGS,
    SERVICE_LIST_NOTIFICATIONS,
    SERVICE_LIST_WATCHES,
    SERVICE_PAUSE_WATCH,
    SERVICE_PREPARE_OPERATION,
    SERVICE_RESUME_WATCH,
    SERVICE_REVOKE_AUTO_BOOKING,
    SERVICE_SELECT_WATCH_SLOT,
    SERVICE_UPDATE_WATCH,
)
from .coordinator import (
    PlanetFitnessConfigEntry,
    PlanetFitnessRuntimeData,
    _apply_slot_filter,
)
from .hours import build_club_hours
from .models import (
    SLOT_MATCH_MODE_FULL,
    SLOT_MATCH_MODES,
    AppointmentSlot,
    BenefitAvailability,
    BookingOutcome,
    BookingsFetchResult,
    BookingStatus,
    CancellationPolicyStatus,
    NotificationStatus,
    SelectionPreference,
    SlotFilter,
    WatchMode,
    WatchStatus,
    format_decimal_amount,
    normalize_text,
    parse_currency,
    parse_decimal_amount,
    parse_hhmm_minutes,
    parse_hhmm_strict,
    parse_magicline_datetime,
    parse_zone,
)
from .reconciliation import BookingMatchResult
from .reconciliation import extract_provider_booking_id as _extract_provider_booking_id
from .reconciliation import find_matching_booking as _find_matching_booking
from .reconciliation import outcome_from_booking as _outcome_from_booking
from .reconciliation import validate_acknowledged_price as _validate_acknowledged_price
from .reply_parser import parse_user_reply
from .trend import (
    compare_to_historic,
    find_best_window,
    find_quietest_hour,
    upcoming_expected_hours,
)
from .watches import (
    AutonomousWatch,
    PreWriteValidationError,
    SelectionContext,
    SlotUnavailableBeforeBookingError,
    _format_date_es,
    _format_price_spanish,
)

_LOGGER = logging.getLogger(__name__)
_WRITE_LOCKS: dict[str, asyncio.Lock] = {}

CHECK_AVAILABILITY_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Optional("benefit_id"): vol.Coerce(int),
        vol.Optional("service_name"): cv.string,
        vol.Optional("horizon_days", default=DEFAULT_HORIZON_DAYS): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_HORIZON_DAYS, max=MAX_HORIZON_DAYS)
        ),
        vol.Optional("start_date"): cv.string,
        vol.Optional("end_date"): cv.string,
        vol.Optional("after_datetime"): cv.string,
        vol.Optional("weekdays"): vol.All(cv.ensure_list, [vol.In(ALL_WEEKDAYS)]),
        vol.Optional("time_from"): cv.string,
        vol.Optional("time_to"): cv.string,
        vol.Optional("match_mode", default=SLOT_MATCH_MODE_FULL): vol.In(
            SLOT_MATCH_MODES
        ),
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
        vol.Optional("acknowledged_member_terms", default=False): cv.boolean,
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
        vol.Optional("service_name"): cv.string,
        vol.Optional("start_date"): cv.string,
        vol.Required("end_date"): cv.string,
        vol.Optional("weekdays"): vol.All(cv.ensure_list, [vol.In(ALL_WEEKDAYS)]),
        vol.Optional("time_from"): cv.string,
        vol.Optional("time_to"): cv.string,
        vol.Optional("match_mode", default=SLOT_MATCH_MODE_FULL): vol.In(
            SLOT_MATCH_MODES
        ),
        vol.Optional("mode", default=WatchMode.NOTIFY_ONLY.value): vol.In(
            [m.value for m in WatchMode]
        ),
        vol.Optional(
            "preference", default=SelectionPreference.EARLIEST.value
        ): vol.In([p.value for p in SelectionPreference]),
        vol.Optional("preferred_time"): cv.string,
        vol.Optional("preferred_days"): vol.All(
            cv.ensure_list, [vol.In(ALL_WEEKDAYS)]
        ),
        vol.Optional("before_next_booking", default=False): cv.boolean,
        vol.Optional("min_lead_minutes", default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=240)
        ),
        vol.Optional("ttl_hours"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=24 * MAX_WATCH_HORIZON_DAYS)
        ),
        vol.Optional("requester_id"): cv.string,
        vol.Optional("chat_id"): cv.string,
        vol.Optional("authorize_auto_book", default=False): cv.boolean,
        vol.Optional("max_cost_amount", default="0.00"): vol.Any(int, float, str),
        vol.Optional("authorized_currency", default="EUR"): cv.string,
        vol.Optional("allow_contingent", default=False): cv.boolean,
        vol.Optional("allow_waiting_list", default=False): cv.boolean,
    }
)

LIST_WATCHES_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Optional("include_finished", default=False): cv.boolean,
    }
)

GET_WATCH_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("watch_id"): cv.string,
    }
)

UPDATE_WATCH_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("watch_id"): cv.string,
        vol.Optional("label"): cv.string,
        vol.Optional("start_date"): cv.string,
        vol.Optional("end_date"): cv.string,
        vol.Optional("weekdays"): vol.All(cv.ensure_list, [vol.In(ALL_WEEKDAYS)]),
        vol.Optional("time_from"): cv.string,
        vol.Optional("time_to"): cv.string,
        vol.Optional("match_mode"): vol.In(SLOT_MATCH_MODES),
        vol.Optional("mode"): vol.In([m.value for m in WatchMode]),
        vol.Optional("preference"): vol.In([p.value for p in SelectionPreference]),
        vol.Optional("preferred_time"): cv.string,
        vol.Optional("preferred_days"): vol.All(
            cv.ensure_list, [vol.In(ALL_WEEKDAYS)]
        ),
        vol.Optional("before_next_booking"): cv.boolean,
        vol.Optional("reauthorize_auto_book", default=False): cv.boolean,
    }
)

WATCH_ID_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("watch_id"): cv.string,
    }
)

CANCEL_WATCH_SCHEMA = WATCH_ID_SCHEMA

CANCEL_ALL_WATCHES_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Optional("requester_id"): cv.string,
    }
)

SELECT_WATCH_SLOT_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("watch_id"): cv.string,
        vol.Required("requester_id"): cv.string,
        vol.Required("chat_id"): cv.string,
        vol.Optional("context_id"): cv.string,
        vol.Optional("option_index"): vol.All(vol.Coerce(int), vol.Range(min=1, max=10)),
        vol.Optional("time_hhmm"): cv.string,
        vol.Optional("confirm", default=False): cv.boolean,
        vol.Optional("acknowledged_contingent", default=False): cv.boolean,
    }
)

LIST_NOTIFICATIONS_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Optional("status"): vol.In([s.value for s in NotificationStatus]),
    }
)

ACKNOWLEDGE_NOTIFICATION_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("notification_id"): cv.string,
        vol.Required("status"): vol.In([s.value for s in NotificationStatus]),
        vol.Optional("bridge_message_id"): cv.string,
        vol.Optional("error"): cv.string,
    }
)

AUTHORIZE_AUTO_BOOK_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("watch_id"): cv.string,
        vol.Required("requester_id"): cv.string,
        vol.Required("chat_id"): cv.string,
        vol.Optional("max_cost_amount", default="0.00"): vol.Any(int, float, str),
        vol.Optional("authorized_currency", default="EUR"): cv.string,
        vol.Optional("allow_contingent", default=False): cv.boolean,
        vol.Optional("allow_waiting_list", default=False): cv.boolean,
    }
)

REVOKE_AUTO_BOOK_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("watch_id"): cv.string,
        vol.Optional("fallback_mode", default=WatchMode.NOTIFY_AND_SELECT.value): vol.In(
            [WatchMode.NOTIFY_ONLY.value, WatchMode.NOTIFY_AND_SELECT.value]
        ),
    }
)

GET_WATCH_HISTORY_SCHEMA = vol.Schema({vol.Optional("entry_id"): cv.string})

HANDLE_REPLY_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("text"): cv.string,
        vol.Required("requester_id"): cv.string,
        vol.Required("chat_id"): cv.string,
        vol.Optional("message_id"): cv.string,
        vol.Optional("quoted_message_id"): cv.string,
        vol.Optional("watch_id"): cv.string,
        vol.Optional("acknowledged_contingent", default=False): cv.boolean,
    }
)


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


async def _fetch_bookings_detailed(
    runtime: PlanetFitnessRuntimeData, *, zone_id: str
) -> BookingsFetchResult:
    """Fetch immutable BookingsFetchResult without relying on shared mutable state."""
    detailed_fn = getattr(runtime.client, "async_get_bookings_detailed", None)
    if inspect.iscoroutinefunction(detailed_fn):
        res = await detailed_fn(zone_id=zone_id)
        if isinstance(res, BookingsFetchResult):
            return res
    items = await runtime.client.async_get_bookings(zone_id=zone_id)
    return BookingsFetchResult(
        bookings=tuple(items),
        raw_booking_ids=frozenset(b.booking_id for b in items),
        raw_numeric_ids=frozenset(
            b.numeric_id for b in items if b.numeric_id is not None
        ),
        skipped_records=0,
        truncated=getattr(runtime.client, "last_bookings_truncated", False) is True,
    )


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
) -> tuple[BookingMatchResult | None, bool, bool]:
    """Read-only reconciliation returning (match, comm_err, list_complete)."""
    last_match: BookingMatchResult = BookingMatchResult(status="none")
    last_complete = True
    for attempt in range(RECONCILE_READ_RETRIES + 1):
        try:
            fetch = await _fetch_bookings_detailed(runtime, zone_id=zone_id)
        except PlanetFitnessError:
            return None, True, False
        last_complete = fetch.complete
        match = _find_matching_booking(
            fetch.bookings,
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
            complete=fetch.complete,
        )
        last_match = match
        if match.status != "none":
            return match, False, last_complete
        if attempt < RECONCILE_READ_RETRIES:
            await asyncio.sleep(RECONCILE_READ_DELAY_SECONDS * (attempt + 1))
    return last_match, False, last_complete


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
    """Register domain-level Planet Fitness España services once and bind callbacks."""
    already_registered = hass.services.has_service(DOMAIN, SERVICE_CHECK_AVAILABILITY)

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

        req_service_name = str(call.data.get("service_name") or "").strip()
        if call.data.get("benefit_id") is not None:
            benefit_ids = [int(call.data["benefit_id"])]
        elif req_service_name:
            cached_map_lookup = runtime.cuts.raw_data or runtime.cuts.data or {}
            needle = normalize_text(req_service_name)
            matched_ids = [
                bid
                for bid, av in cached_map_lookup.items()
                if normalize_text(av.benefit_name) == needle
                or needle in normalize_text(av.benefit_name)
            ]
            if not matched_ids:
                try:
                    discovered = await runtime.client.async_get_benefits(runtime.studio_id)
                except PlanetFitnessError as err:
                    raise HomeAssistantError(f"Error discovering services: {err}") from err
                matched_ids = [
                    b.benefit_id
                    for b in discovered
                    if normalize_text(b.name) == needle or needle in normalize_text(b.name)
                ]
            if not matched_ids:
                raise ServiceValidationError(f"Unknown service_name: {req_service_name}")
            benefit_ids = matched_ids
        else:
            benefit_ids = (
                list(runtime.cuts.benefit_ids)
                or sorted((runtime.cuts.data or {}).keys())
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
            match_mode=str(call.data.get("match_mode") or SLOT_MATCH_MODE_FULL),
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

            avail = _apply_slot_filter(raw_avail, req_filter, zone_id=zone_id)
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
            fetch = await _fetch_bookings_detailed(
                runtime, zone_id=runtime.bookings.zone_id
            )
        except PlanetFitnessError as err:
            raise HomeAssistantError(f"Error fetching bookings: {err}") from err
        bookings = fetch.bookings
        return {
            "club_name": runtime.studio_name,
            "bookings_count": len(bookings),
            "truncated": fetch.truncated,
            "skipped_records": fetch.skipped_records,
            "complete": fetch.complete,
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

    def _journaled(operation):
        """The caller holds the account lock through preflight, dispatch and settlement."""
        @wraps(operation)
        async def run(entry, data, **kwargs):
            manager = entry.runtime_data.watches
            watch = data.get("_watch")
            manager.check_dispatch(watch.watch_id if watch else None)
            for other in hass.config_entries.async_entries(DOMAIN):
                if (other is not entry and other.data.get("account_hash") == entry.data.get("account_hash")):
                    if not getattr(other, "runtime_data", None):
                        raise ServiceValidationError("Another membership entry is offline")
                    other.runtime_data.watches.check_dispatch()
            manager.dispatching = True
            try:
                try:
                    result = await operation(entry, data, **kwargs)
                except ServiceValidationError as err:
                    if "_sent" not in data:
                        raise
                    raise HomeAssistantError("Write outcome unknown. Check bookings") from err
                if "_sent" in data:
                    await manager.async_finish_dispatch(data["_sent"], result)
                return result
            finally:
                manager.dispatching = False
        return run

    async def _dispatch_gate(entry, data, *, target, kind, title, existing=(), pricing=None):
        rt = entry.runtime_data
        watch = data.get("_watch")
        start, end = target.start.astimezone(UTC), target.end.astimezone(UTC)
        if target.studio_id != rt.studio_id or end <= start:
            raise ServiceValidationError("Invalid studio or schedule")
        if any(b.booking_status != BookingStatus.CANCELED
               and start < b.end.astimezone(UTC) and b.start.astimezone(UTC) < end
               for b in existing):
            raise ServiceValidationError("Existing booking overlaps this time")
        if pricing and data.get("_pricing", pricing.as_dict()) != pricing.as_dict():
            raise ServiceValidationError("Pricing or benefit conditions changed")
        if watch:
            is_interactive_member = (
                data.get("_context") is not None
                and pricing is not None
                and pricing.member_only_unpriced
                and data.get("acknowledged_member_terms") is True
            )
            if not is_interactive_member and (pricing is None or pricing.amount != 0):
                raise ServiceValidationError("Paid watch operations are disabled")
        def validate():
            _require_writes_enabled(rt)
            now = datetime.now(UTC)
            if (entry.runtime_data is not rt or rt.watches.closing or start <= now
                    or (pricing and pricing.consumes_contingent and not rt.allow_contingent_booking)):
                raise ServiceValidationError("Operation no longer authorized")
            if not watch:
                return
            if (watch.expires_at <= now or watch.entry_id != entry.entry_id
                    or watch.account_hash != entry.data.get("account_hash")
                    or watch.studio_id != rt.studio_id or not watch.matches_slot(target)
                    or watch.status != WatchStatus.BOOKING_IN_PROGRESS
                    or start <= now + timedelta(minutes=watch.min_lead_minutes)
                    or (watch.service_duration_minutes is not None
                        and end - start != timedelta(minutes=watch.service_duration_minutes))):
                raise ServiceValidationError("Watch scope changed")
            if watch.before_next_booking and not any(
                b.booking_status == BookingStatus.BOOKED and b.start.astimezone(UTC) > start
                and b.benefit_id == target.benefit_id for b in existing
            ):
                raise ServiceValidationError("No compatible later reservation")
            ctx = data.get("_context")
            if ctx:
                if not ctx.is_open(now) or not ctx.belongs_to(watch):
                    raise ServiceValidationError("Offer expired or invalid")
                return
            auth = watch.pre_authorization
            if (watch.mode != WatchMode.AUTO_BOOK or auth is None or not auth.benefit_id
                    or auth != data.get("_authorization") or auth.watch_id != watch.watch_id
                    or auth.max_bookings != 1 or auth.granted_at > now
                    or not watch.requester_id or not watch.chat_id):
                raise ServiceValidationError("Authorization no longer valid")
            valid, reason = auth.check_valid(
                now_utc=now, entry_id=entry.entry_id, account_hash=watch.account_hash,
                studio_id=rt.studio_id, benefit_id=target.benefit_id, pricing=pricing,
                allow_entry_booking_writes=rt.allow_booking_writes,
                allow_entry_auto_booking=rt.allow_auto_booking,
                allow_entry_contingent=rt.allow_contingent_booking,
                requester_id=watch.requester_id, chat_id=watch.chat_id, slot=target,
            )
            if not valid:
                raise ServiceValidationError(reason)
        validate()
        evidence = {
            "key": f"{kind}:{start.isoformat()}:{end.isoformat()}",
            "item_type": kind, "title": title, "studio_id": rt.studio_id,
            "benefit_id": target.benefit_id, "course_id": getattr(target, "course_id", None),
            "resource_ids": list(getattr(target, "resource_ids", ()) or ()),
            "start": start.isoformat(), "end": end.isoformat(),
            "exclude_booking_ids": sorted({b.booking_id for b in existing}
                | {str(b.numeric_id) for b in existing if b.numeric_id is not None}),
        }
        if kind == "CANCEL":
            evidence.update(booking_id=target.booking_id, numeric_id=target.numeric_id)
        record = await rt.watches.async_prepare_dispatch(evidence, watch)
        validate()
        data["_sent"] = record

    @_journaled
    async def _do_book_appointment(
        entry: PlanetFitnessConfigEntry,
        data: dict[str, Any],
        *,
        from_auto_book: bool = False,
        expected_resource_ids: Sequence[int] | None = None,
    ) -> dict[str, Any]:
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)
        if from_auto_book and not runtime.allow_auto_booking:
            raise ServiceValidationError(
                "Autonomous booking is disabled; enable 'Permitir búsquedas con reserva automática' in options"
            )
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

        # 1. Re-validate live availability (bypassing in-flight coalesce), service name & strict Decimal pricing
        try:
            avail = await runtime.client.async_get_benefit_availability(
                runtime.studio_id,
                benefit_id,
                horizon_days=7,
                studio_detail=runtime.club.data.detail if runtime.club.data else None,
                start_day=req_start.date(),
                bypass_coalesce=True,
            )
        except PlanetFitnessError as err:
            raise HomeAssistantError(
                f"Unable to verify live availability before booking: {err}"
            ) from err

        if normalize_text(data["service_name"]) != normalize_text(avail.benefit_name):
            raise ServiceValidationError(
                f"service_name mismatch: expected '{avail.benefit_name}'"
            )

        if (
            avail.pricing.member_only_unpriced
            and bool(data.get("acknowledged_member_terms", False))
            and not from_auto_book
        ):
            ack_cost = None
            ack_currency = None
        else:
            ack_cost, ack_currency = _validate_acknowledged_price(
                data["acknowledged_cost"],
                data.get("acknowledged_currency"),
                avail.pricing,
                acknowledged_contingent=bool(data.get("acknowledged_contingent", False)),
            )
        if avail.pricing.consumes_contingent and not runtime.allow_contingent_booking:
            raise ServiceValidationError(
                "Contingent/voucher bookings are disabled in integration options"
            )

        matching_slots = [
            s
            for s in avail.slots
            if s.start.astimezone(UTC) == req_start.astimezone(UTC)
            and s.end.astimezone(UTC) == req_end.astimezone(UTC)
            and s.bookable and not s.already_booked and not s.on_waiting_list
            and s.studio_id == runtime.studio_id and s.benefit_id == benefit_id
        ]
        if avail.benefit_id != benefit_id or avail.studio_id != runtime.studio_id or avail.usable is not True:
            raise ServiceValidationError("Service is not available")
        if expected_resource_ids is None:
            expected_resource_ids = data.get("_resources")
        if expected_resource_ids is not None:
            exp_sorted = sorted(int(r) for r in expected_resource_ids)
            slot = next(
                (s for s in matching_slots if sorted(s.resource_ids) == exp_sorted),
                None,
            )
        else:
            if len(matching_slots) > 1:
                raise ServiceValidationError("Multiple resources match. Select one exact offer")
            slot = matching_slots[0] if matching_slots else None
        if slot is None:
            if from_auto_book:
                raise SlotUnavailableBeforeBookingError(
                    "Requested slot is no longer available or resource changed"
                )
            raise ServiceValidationError(
                "Requested slot is no longer available or not bookable"
            )

        # 2. Prevent duplicate booking & record pre-existing IDs before POST (check completeness!)
        try:
            pre_fetch = await _fetch_bookings_detailed(runtime, zone_id=zone_id)
        except PlanetFitnessError as err:
            raise HomeAssistantError(
                f"Unable to check existing bookings before writing: {err}"
            ) from err
        if not pre_fetch.complete:
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "reason": "incomplete_pre_write_bookings_list",
            }
        existing = pre_fetch.bookings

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

        await _dispatch_gate(entry, data, target=slot, kind="APPOINTMENT", title=avail.benefit_name,
                             existing=existing, pricing=avail.pricing)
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
            provider_booking_id = _extract_provider_booking_id(provider_result)
        except ValueError:
            await runtime.watches.async_note_response(data["_sent"], None, malformed=True)
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "reason": "malformed_provider_booking_id",
            }

        await runtime.watches.async_note_response(data["_sent"], provider_booking_id)
        post_match, comm_err, list_complete = await _reconcile_after_write(
            runtime,
            zone_id=zone_id,
            booking_id=provider_booking_id,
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
        runtime.cuts.async_update_listeners()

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

        if not list_complete:
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "reason": "partial_bookings_list",
            }

        return {
            "outcome": BookingOutcome.UNKNOWN_RESULT.value,
            "confirmed": False,
            "already_booked": False,
            "reason": "write_communication_error" if write_err else "not_yet_visible",
        }

    @_journaled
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
        if target.pricing.consumes_contingent and not runtime.allow_contingent_booking:
            raise ServiceValidationError(
                "Contingent/voucher bookings are disabled in integration options"
            )

        # 2. Prevent duplicate class booking & capture pre-existing IDs (check completeness!)
        try:
            pre_fetch = await _fetch_bookings_detailed(runtime, zone_id=zone_id)
        except PlanetFitnessError as err:
            raise HomeAssistantError(
                f"Unable to check existing bookings before class write: {err}"
            ) from err
        if not pre_fetch.complete:
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "waiting_list": False,
                "reason": "incomplete_pre_write_bookings_list",
            }
        existing = pre_fetch.bookings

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

        await _dispatch_gate(entry, data, target=target, kind="COURSE", title=target.name,
                             existing=existing, pricing=target.pricing)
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
            provider_booking_id = _extract_provider_booking_id(provider_result)
        except ValueError:
            await runtime.watches.async_note_response(data["_sent"], None, malformed=True)
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "waiting_list": False,
                "reason": "malformed_provider_booking_id",
            }

        await runtime.watches.async_note_response(data["_sent"], provider_booking_id)
        post_match, comm_err, list_complete = await _reconcile_after_write(
            runtime,
            zone_id=zone_id,
            booking_id=provider_booking_id,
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

        if not list_complete:
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "already_booked": False,
                "waiting_list": False,
                "reason": "partial_bookings_list",
            }

        return {
            "outcome": BookingOutcome.UNKNOWN_RESULT.value,
            "confirmed": False,
            "already_booked": False,
            "waiting_list": False,
            "reason": "write_communication_error" if write_err else "not_yet_visible",
        }

    @_journaled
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
            by_num = [
                b
                for b in bookings
                if b.numeric_id is not None and str(b.numeric_id) == booking_id
            ]
            if len(by_num) == 1:
                target = by_num[0]
        if target is None:
            raise ServiceValidationError(
                "Booking not found in this member's Mis reservas"
            )
        booking_id = target.booking_id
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

        await _dispatch_gate(entry, data, target=target, kind="CANCEL", title=target.title)
        write_err: Exception | None = None
        try:
            await runtime.client.async_cancel_booking(
                target.booking_id, target.numeric_id
            )
        except PlanetFitnessError as err:
            write_err = err

        confirmed_absent_reads = 0
        required_clean_reads = 2 if write_err is not None else 1
        last_fetch: BookingsFetchResult | None = None
        for attempt in range(RECONCILE_READ_RETRIES + 1):
            try:
                fetch = await _fetch_bookings_detailed(runtime, zone_id=zone_id)
            except PlanetFitnessError:
                return {
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "confirmed": False,
                    "booking_id": booking_id,
                    "title": target.title,
                    "reason": "reconciliation_communication_error",
                }
            last_fetch = fetch
            still_present = fetch.contains_id(booking_id, target.numeric_id)
            if still_present:
                confirmed_absent_reads = 0
            elif fetch.complete:
                confirmed_absent_reads += 1
                if confirmed_absent_reads >= required_clean_reads:
                    break
            elif fetch.truncated:
                # Paginated/truncated response cannot become complete by repeating the same page
                confirmed_absent_reads = 0
                break
            else:
                # Malformed/skipped-record response can NEVER confirm removal; retry bounded read-only
                confirmed_absent_reads = 0

            if attempt < RECONCILE_READ_RETRIES:
                await asyncio.sleep(RECONCILE_READ_DELAY_SECONDS * (attempt + 1))

        if runtime.bookings is not None:
            await runtime.bookings.async_request_refresh()
        runtime.cuts.async_update_listeners()

        if confirmed_absent_reads >= required_clean_reads:
            return {
                "outcome": BookingOutcome.CANCELED.value,
                "confirmed": True,
                "booking_id": booking_id,
                "title": target.title,
                "policy_status": rule.status.value,
            }

        if last_fetch is None or not last_fetch.complete:
            if last_fetch and last_fetch.contains_id(booking_id, target.numeric_id):
                reason = "incomplete_booking_record_still_present"
            elif last_fetch and last_fetch.truncated:
                reason = "partial_bookings_list"
            else:
                reason = "incomplete_bookings_list"
            return {
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "confirmed": False,
                "booking_id": booking_id,
                "title": target.title,
                "reason": reason,
            }

        if last_fetch.contains_id(booking_id, target.numeric_id):
            if write_err is not None:
                raise HomeAssistantError(
                    f"Cancellation not confirmed in Mis reservas: {write_err}"
                ) from write_err
            raise HomeAssistantError(
                "Booking is still present in Mis reservas after cancellation attempt"
            )

        return {
            "outcome": BookingOutcome.UNKNOWN_RESULT.value,
            "confirmed": False,
            "booking_id": booking_id,
            "title": target.title,
            "reason": "unconfirmed_absence_after_write_error",
        }

    async def handle_book_appointment(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        async with _write_lock(entry.data.get("account_hash") or entry.entry_id):
            return await _do_book_appointment(entry, dict(call.data))

    async def handle_book_class(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        async with _write_lock(entry.data.get("account_hash") or entry.entry_id):
            return await _do_book_class(entry, dict(call.data))

    async def handle_cancel_booking(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        async with _write_lock(entry.data.get("account_hash") or entry.entry_id):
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
            raw_bid = call.data.get("benefit_id")
            if raw_bid is not None and int(raw_bid) <= 0:
                raw_bid = None
            resolved_bid, _, _ = _resolve_benefit_id(
                runtime, raw_bid, call.data.get("service_name")
            )
            if not resolved_bid or not call.data.get("start_datetime"):
                raise ServiceValidationError(
                    "benefit_id (or service_name) and start_datetime are required"
                )
            bid = int(resolved_bid)
            req_start = parse_magicline_datetime(call.data["start_datetime"], zone_id)
            raw_end = call.data.get("end_datetime")
            req_end = parse_magicline_datetime(raw_end, zone_id) if raw_end else None
            if not req_start or (raw_end and not req_end):
                raise ServiceValidationError("Invalid start_datetime or end_datetime")
            try:
                avail = await runtime.client.async_get_benefit_availability(
                    runtime.studio_id,
                    bid,
                    horizon_days=7,
                    studio_detail=runtime.club.data.detail if runtime.club.data else None,
                    start_day=req_start.date(),
                    bypass_coalesce=True,
                )
            except PlanetFitnessError as err:
                raise HomeAssistantError(f"Error verifying slot: {err}") from err
            if (
                not avail.pricing.is_bookable_cost_known
                and not avail.pricing.member_only_unpriced
            ):
                raise ServiceValidationError(
                    "Cannot prepare booking: provider price is unknown or service unavailable"
                )
            if avail.pricing.consumes_contingent and not runtime.allow_contingent_booking:
                raise ServiceValidationError(
                    "Cannot prepare booking: contingent/voucher bookings are disabled in integration options"
                )
            if req_end is not None:
                slot = next(
                    (
                        s
                        for s in avail.slots
                        if s.start.astimezone(UTC) == req_start.astimezone(UTC)
                        and s.end.astimezone(UTC) == req_end.astimezone(UTC)
                        and s.bookable
                    ),
                    None,
                )
            else:
                start_matches = [
                    s
                    for s in avail.slots
                    if s.start.astimezone(UTC) == req_start.astimezone(UTC) and s.bookable
                ]
                unique_ends = {s.end.astimezone(UTC) for s in start_matches}
                slot = start_matches[0] if len(unique_ends) == 1 else None
            if slot is None:
                raise ServiceValidationError("Requested slot is not available")
            duration_min = avail.duration_minutes or max(
                1, int((slot.end - slot.start).total_seconds() // 60)
            )
            cost_str = _format_price_spanish(avail.pricing)
            params = {
                "club_name": runtime.studio_name,
                "_resources": list(slot.resource_ids),
                "_pricing": avail.pricing.as_dict(),
                "benefit_id": bid,
                "service_name": avail.benefit_name,
                "start_datetime": slot.raw_start,
                "end_datetime": slot.raw_end,
                "acknowledged_cost": format_decimal_amount(avail.pricing.amount) or "0.00",
                "acknowledged_currency": avail.pricing.currency,
                "acknowledged_contingent": avail.pricing.consumes_contingent,
                "acknowledged_member_terms": avail.pricing.member_only_unpriced,
                "acknowledged_terms": True,
                "confirm": True,
            }
            tz_local = parse_zone(zone_id)
            st_l = slot.start.astimezone(tz_local)
            en_l = slot.end.astimezone(tz_local)
            summary = (
                f"Cita de {avail.benefit_name} en {runtime.studio_name} el "
                f"{st_l.strftime('%d/%m/%Y')} de {st_l.strftime('%H:%M')} a {en_l.strftime('%H:%M')} "
                f"({duration_min} min), {cost_str}."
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
            if not target.pricing.is_bookable_cost_known or target.pricing.amount is None:
                raise ServiceValidationError(
                    "Cannot prepare class booking: provider price is unknown"
                )
            if target.pricing.consumes_contingent and not runtime.allow_contingent_booking:
                raise ServiceValidationError(
                    "Cannot prepare class booking: contingent/voucher bookings are disabled in integration options"
                )
            want_wl = bool(call.data.get("waiting_list", False))
            duration_min = max(1, int((target.end - target.start).total_seconds() // 60))
            cost_str = _format_price_spanish(target.pricing)
            params = {
                "club_name": runtime.studio_name,
                "_pricing": target.pricing.as_dict(),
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
            tz_local = parse_zone(zone_id)
            st_l = target.start.astimezone(tz_local)
            en_l = target.end.astimezone(tz_local)
            summary = (
                f"Clase {target.name}{wl_text} en {runtime.studio_name} el "
                f"{st_l.strftime('%d/%m/%Y')} de {st_l.strftime('%H:%M')} a {en_l.strftime('%H:%M')} "
                f"({duration_min} min), {cost_str}."
            )
        else:
            bid_str = str(call.data.get("booking_id") or "").strip()
            if not bid_str:
                raise ServiceValidationError("booking_id is required to prepare cancellation")
            try:
                fetch = await _fetch_bookings_detailed(runtime, zone_id=zone_id)
            except PlanetFitnessError as err:
                raise HomeAssistantError(f"Error verifying booking: {err}") from err
            target_b = next((b for b in fetch.bookings if b.booking_id == bid_str), None)
            if target_b is None:
                by_num = [
                    b
                    for b in fetch.bookings
                    if b.numeric_id is not None and str(b.numeric_id) == bid_str
                ]
                if len(by_num) == 1:
                    target_b = by_num[0]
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
                f"con penalización de {format_decimal_amount(rule.penalty_amount)} {rule.penalty_currency}"
                if rule.has_penalty
                else "sin penalización"
            )
            duration_min = max(1, int((target_b.end - target_b.start).total_seconds() // 60))
            tz_local = parse_zone(zone_id)
            st_l = target_b.start.astimezone(tz_local)
            en_l = target_b.end.astimezone(tz_local)
            summary = (
                f"Cancelar {target_b.title} en {target_b.studio_name or runtime.studio_name} el "
                f"{st_l.strftime('%d/%m/%Y')} de {st_l.strftime('%H:%M')} a {en_l.strftime('%H:%M')} "
                f"({duration_min} min), {pen_text}."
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

        async with _write_lock(entry.data.get("account_hash") or entry.entry_id):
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

    async def _execute_watch_auto_book(
        entry: PlanetFitnessConfigEntry,
        watch: AutonomousWatch,
        avail: BenefitAvailability,
        slot: AppointmentSlot,
    ) -> dict[str, Any]:
        """Lock-protected executor re-verifying pre-auth & master options right before writing."""
        async with _write_lock(entry.data.get("account_hash") or entry.entry_id):
            rt = entry.runtime_data
            fresh_watch = await rt.watches.async_get(watch.watch_id)
            if (
                fresh_watch is None
                or fresh_watch.pre_authorization is None
                or not fresh_watch.pre_authorization.is_active
            ):
                raise SlotUnavailableBeforeBookingError(
                    "Pre-authorization was revoked or consumed before execution"
                )
            ok_now, err_now = fresh_watch.pre_authorization.check_valid(
                now_utc=datetime.now(UTC),
                entry_id=entry.entry_id,
                account_hash=entry.data.get("account_hash"),
                studio_id=rt.studio_id,
                benefit_id=avail.benefit_id,
                pricing=avail.pricing,
                allow_entry_booking_writes=rt.allow_booking_writes,
                allow_entry_auto_booking=rt.allow_auto_booking,
                allow_entry_contingent=rt.allow_contingent_booking,
                requester_id=fresh_watch.requester_id,
                chat_id=fresh_watch.chat_id,
                slot=slot,
            )
            if not ok_now:
                raise PreWriteValidationError(f"Auto-booking blocked: {err_now}")
            try:
                return await _do_book_appointment(
                    entry,
                    {
                        "_watch": fresh_watch,
                        "_pricing": avail.pricing.as_dict(),
                        "_authorization": fresh_watch.pre_authorization,
                        "club_name": rt.studio_name,
                        "benefit_id": avail.benefit_id,
                        "service_name": avail.benefit_name,
                        "start_datetime": slot.raw_start,
                        "end_datetime": slot.raw_end,
                        "acknowledged_cost": format_decimal_amount(avail.pricing.amount)
                        or "0.00",
                        "acknowledged_currency": avail.pricing.currency,
                        "acknowledged_contingent": bool(
                            fresh_watch.pre_authorization.allow_contingent
                        ),
                        "acknowledged_terms": True,
                        "confirm": True,
                    },
                    from_auto_book=True,
                    expected_resource_ids=slot.resource_ids,
                )
            except ServiceValidationError as err:
                # Validation failed strictly BEFORE any POST was dispatched
                raise PreWriteValidationError(str(err)) from err

    def _bind_auto_book_callbacks() -> None:
        for entry in hass.config_entries.async_entries(DOMAIN):
            if hasattr(entry, "runtime_data") and entry.runtime_data is not None:
                rt = entry.runtime_data

                async def _cb(
                    w: AutonomousWatch,
                    av: BenefitAvailability,
                    sl: AppointmentSlot,
                    _entry: PlanetFitnessConfigEntry = entry,
                ) -> dict[str, Any]:
                    return await _execute_watch_auto_book(_entry, w, av, sl)

                rt.cuts.set_auto_book_callback(_cb)

    def _resolve_benefit_id(
        runtime: PlanetFitnessRuntimeData,
        raw_benefit_id: Any,
        raw_service_name: str | None,
    ) -> tuple[int | None, str | None, int | None]:
        cached = runtime.cuts.raw_data or runtime.cuts.data or {}
        if raw_benefit_id is not None:
            bid = int(raw_benefit_id)
            av = cached.get(bid)
            return bid, (av.benefit_name if av else raw_service_name), (av.duration_minutes if av else None)
        if raw_service_name:
            needle = normalize_text(raw_service_name)
            for bid, av in cached.items():
                if normalize_text(av.benefit_name) == needle or needle in normalize_text(av.benefit_name):
                    return bid, av.benefit_name, av.duration_minutes
        if len(cached) == 1:
            bid, av = next(iter(cached.items()))
            return bid, av.benefit_name, av.duration_minutes
        return None, raw_service_name, None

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
        f_min = parse_hhmm_minutes(t_from_raw)
        t_min = parse_hhmm_minutes(t_to_raw)
        if f_min is None or t_min is None:
            raise ServiceValidationError("Invalid time_from/time_to format (HH:MM)")

        pref_time = call.data.get("preferred_time")
        if pref_time and parse_hhmm_minutes(str(pref_time)) is None:
            raise ServiceValidationError("Invalid preferred_time format (HH:MM)")

        max_cost = parse_decimal_amount(call.data.get("max_cost_amount", "0.00"))
        if max_cost is None:
            raise ServiceValidationError("Invalid max_cost_amount")
        auth_cur = parse_currency(call.data.get("authorized_currency", "EUR"))
        if auth_cur is None:
            raise ServiceValidationError("Invalid authorized_currency")

        bid, svc_name, dur_min = _resolve_benefit_id(
            runtime, call.data.get("benefit_id"), call.data.get("service_name")
        )
        mode = WatchMode(str(call.data["mode"]))
        pref = SelectionPreference(str(call.data["preference"]))

        try:
            watch = await runtime.watches.async_create(
                label=str(call.data["label"]),
                benefit_id=bid,
                service_name=svc_name,
                service_duration_minutes=dur_min,
                start_date=start_d,
                end_date=end_d,
                weekdays=tuple(call.data.get("weekdays") or ALL_WEEKDAYS),
                time_from=t_from_raw,
                time_to=t_to_raw,
                match_mode=str(call.data.get("match_mode") or SLOT_MATCH_MODE_FULL),
                mode=mode,
                preference=pref,
                preferred_time=str(pref_time).strip() if pref_time else None,
                preferred_days=tuple(call.data.get("preferred_days") or ()),
                before_next_booking=bool(call.data.get("before_next_booking", False)),
                min_lead_minutes=int(call.data.get("min_lead_minutes", 0)),
                ttl_hours=(
                    int(call.data["ttl_hours"])
                    if call.data.get("ttl_hours") is not None
                    else None
                ),
                requester_id=call.data.get("requester_id"),
                chat_id=call.data.get("chat_id"),
                authorize_auto_book=bool(call.data.get("authorize_auto_book", False)),
                max_cost_amount=max_cost,
                authorized_currency=auth_cur,
                allow_contingent=bool(call.data.get("allow_contingent", False)),
                allow_waiting_list=bool(call.data.get("allow_waiting_list", False)),
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

        runtime.cuts.refresh_adaptive_interval()
        hass.bus.async_fire(
            EVENT_WATCH_CREATED,
            {
                "watch_id": watch.watch_id,
                "label": watch.label,
                "mode": watch.mode.value,
                "club_name": runtime.studio_name,
                "requester_id": watch.requester_id,
                "chat_id": watch.chat_id,
            },
        )
        await runtime.cuts.async_trigger_watch_check_if_stale()
        return watch.as_dict()

    async def handle_list_watches(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        watches = await entry.runtime_data.watches.async_list(
            include_finished=bool(call.data.get("include_finished", False))
        )
        return {
            "watches_count": len(watches),
            "poll_interval_minutes": entry.runtime_data.cuts.effective_poll_interval_minutes,
            "watches": watches,
        }

    async def handle_get_watch(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        watch = await entry.runtime_data.watches.async_get(call.data["watch_id"])
        if watch is None:
            raise ServiceValidationError(f"Unknown watch_id: {call.data['watch_id']}")
        return watch.as_dict()

    async def handle_update_watch(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        start_d = (
            date.fromisoformat(call.data["start_date"])
            if call.data.get("start_date")
            else None
        )
        end_d = (
            date.fromisoformat(call.data["end_date"])
            if call.data.get("end_date")
            else None
        )
        try:
            watch = await runtime.watches.async_update(
                call.data["watch_id"],
                label=call.data.get("label"),
                start_date=start_d,
                end_date=end_d,
                weekdays=(
                    tuple(call.data["weekdays"])
                    if call.data.get("weekdays") is not None
                    else None
                ),
                time_from=call.data.get("time_from"),
                time_to=call.data.get("time_to"),
                match_mode=call.data.get("match_mode"),
                mode=(
                    WatchMode(call.data["mode"])
                    if call.data.get("mode") is not None
                    else None
                ),
                preference=(
                    SelectionPreference(call.data["preference"])
                    if call.data.get("preference") is not None
                    else None
                ),
                preferred_time=call.data.get("preferred_time"),
                preferred_days=(
                    tuple(call.data["preferred_days"])
                    if call.data.get("preferred_days") is not None
                    else None
                ),
                before_next_booking=call.data.get("before_next_booking"),
                reauthorize_auto_book=bool(
                    call.data.get("reauthorize_auto_book", False)
                ),
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        runtime.cuts.refresh_adaptive_interval()
        runtime.cuts.async_update_listeners()
        hass.bus.async_fire(
            EVENT_WATCH_UPDATED,
            {
                "watch_id": watch.watch_id,
                "label": watch.label,
                "mode": watch.mode.value,
                "status": watch.status.value,
                "club_name": runtime.studio_name,
            },
        )
        return watch.as_dict()

    async def handle_pause_watch(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        try:
            w = await entry.runtime_data.watches.async_pause(call.data["watch_id"])
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        entry.runtime_data.cuts.refresh_adaptive_interval()
        entry.runtime_data.cuts.async_update_listeners()
        return w.as_dict()

    async def handle_resume_watch(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        try:
            w = await entry.runtime_data.watches.async_resume(call.data["watch_id"])
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        await entry.runtime_data.cuts.async_trigger_watch_check_if_stale()
        return w.as_dict()

    async def handle_cancel_watch(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        try:
            removed = await entry.runtime_data.watches.async_cancel(call.data["watch_id"])
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        if not removed:
            raise ServiceValidationError(f"Unknown watch_id: {call.data['watch_id']}")
        entry.runtime_data.cuts.refresh_adaptive_interval()
        entry.runtime_data.cuts.async_update_listeners()
        return {"canceled": True, "watch_id": call.data["watch_id"]}

    async def handle_cancel_all_watches(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        canceled = await entry.runtime_data.watches.async_cancel_all(
            requester_id=call.data.get("requester_id")
        )
        entry.runtime_data.cuts.refresh_adaptive_interval()
        entry.runtime_data.cuts.async_update_listeners()
        return {"canceled_count": len(canceled), "watch_ids": canceled}

    async def handle_get_watch_matches(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        watch = await runtime.watches.async_get(call.data["watch_id"])
        if watch is None:
            raise ServiceValidationError(f"Unknown watch_id: {call.data['watch_id']}")
        zone_id = _runtime_zone(runtime)
        now_local = datetime.now(parse_zone(zone_id))
        bookings = runtime.bookings.data if runtime.bookings and runtime.bookings.data else []
        next_bk = min(
            (
                b.start
                for b in bookings
                if b.start > now_local and b.booking_status != BookingStatus.CANCELED
            ),
            default=None,
        )
        pairs: list[tuple[BenefitAvailability, AppointmentSlot]] = [
            (av, sl)
            for av in (runtime.cuts.raw_data or runtime.cuts.data or {}).values()
            for sl in av.slots
            if sl.start > now_local
            and not sl.already_booked
            and watch.matches_slot(sl, next_booking_start=next_bk)
        ]
        ranked = watch.rank_slots(pairs)
        return {
            "watch_id": watch.watch_id,
            "status": watch.status.value,
            "matches_count": len(ranked),
            "selection_context": (
                watch.selection_context.as_dict() if watch.selection_context else None
            ),
            "matches": [
                {
                    "benefit_id": av.benefit_id,
                    "service_name": av.benefit_name,
                    "start": sl.start.isoformat(),
                    "end": sl.end.isoformat(),
                    "pricing": av.pricing.as_dict(),
                }
                for av, sl in ranked[:15]
            ],
        }

    async def handle_authorize_auto_booking(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        max_cost = parse_decimal_amount(call.data.get("max_cost_amount", "0.00"))
        auth_cur = parse_currency(call.data.get("authorized_currency", "EUR"))
        if max_cost is None or auth_cur is None:
            raise ServiceValidationError("Invalid max_cost_amount or authorized_currency")
        try:
            w = await entry.runtime_data.watches.async_authorize_auto_booking(
                call.data["watch_id"],
                requester_id=call.data["requester_id"],
                chat_id=call.data["chat_id"],
                max_cost_amount=max_cost,
                authorized_currency=auth_cur,
                allow_contingent=bool(call.data.get("allow_contingent", False)),
                allow_waiting_list=bool(call.data.get("allow_waiting_list", False)),
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        await entry.runtime_data.cuts.async_trigger_watch_check_if_stale()
        return w.as_dict()

    async def handle_revoke_auto_booking(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        try:
            w = await entry.runtime_data.watches.async_revoke_auto_booking(
                call.data["watch_id"],
                fallback_mode=WatchMode(call.data["fallback_mode"]),
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        entry.runtime_data.cuts.async_update_listeners()
        return w.as_dict()

    async def handle_get_watch_history(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        hist = await entry.runtime_data.watches.async_get_history()
        return {"count": len(hist), "history": hist}

    async def handle_list_notifications(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        st_raw = call.data.get("status")
        st = NotificationStatus(st_raw) if st_raw else None
        items = await entry.runtime_data.watches.async_list_notifications(status=st)
        return {"count": len(items), "notifications": items}

    async def handle_acknowledge_notification(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        rec = await entry.runtime_data.watches.async_acknowledge_notification(
            call.data["notification_id"],
            status=NotificationStatus(call.data["status"]),
            bridge_message_id=call.data.get("bridge_message_id"),
            error=call.data.get("error"),
        )
        if rec is None:
            raise ServiceValidationError(
                f"Unknown notification_id: {call.data['notification_id']}"
            )
        entry.runtime_data.cuts.async_update_listeners()
        return rec

    async def _execute_watch_selection(
        entry: PlanetFitnessConfigEntry,
        watch: AutonomousWatch,
        *,
        requester_id: str,
        chat_id: str,
        selection_context: SelectionContext | None = None,
        option_index: int | None = None,
        time_hhmm: str | None = None,
        alternative_time: str | None = None,
        acknowledged_contingent: bool = False,
    ) -> dict[str, Any]:
        runtime = entry.runtime_data
        target_ctx_id = (
            selection_context.context_id
            if selection_context is not None
            else (watch.selection_context.context_id if watch.selection_context else None)
        )

        # Acquire write lock FIRST, then re-validate watch, state, and exact context (P0.5!)
        async with _write_lock(entry.data.get("account_hash") or entry.entry_id):
            now_utc = datetime.now(UTC)
            fresh_watch = await runtime.watches.async_get(watch.watch_id, now_utc=now_utc)
            if fresh_watch is None or fresh_watch.status != WatchStatus.AWAITING_SELECTION:
                raise ServiceValidationError("watch_no_longer_active")
            if fresh_watch.pending_booking is not None or fresh_watch.status in (
                WatchStatus.BOOKING_IN_PROGRESS,
                WatchStatus.UNKNOWN_RESULT,
            ):
                raise ServiceValidationError("booking_already_in_progress_or_uncertain")
            if fresh_watch.requester_id and requester_id.strip() != fresh_watch.requester_id.strip():
                raise ServiceValidationError("requester_mismatch")
            if fresh_watch.chat_id and chat_id.strip() != fresh_watch.chat_id.strip():
                raise ServiceValidationError("chat_mismatch")

            all_ctxs = [
                c
                for c in (fresh_watch.selection_context, *fresh_watch.selection_history)
                if c is not None
            ]
            if target_ctx_id is not None:
                ctx = next((c for c in all_ctxs if c.context_id == target_ctx_id), None)
            else:
                ctx = fresh_watch.selection_context
            if (ctx is None or not ctx.is_open(now_utc) or not ctx.belongs_to(fresh_watch)
                    or ctx.account_hash != entry.data.get("account_hash")
                    or fresh_watch.entry_id != entry.entry_id or fresh_watch.studio_id != runtime.studio_id):
                raise ServiceValidationError("selection_context_expired_or_missing")

            opt = None
            if option_index is not None:
                opt = ctx.option_by_index(option_index)
            elif time_hhmm is not None:
                opt = ctx.option_by_hhmm(time_hhmm, alternative_time)
            if opt is None:
                raise ServiceValidationError("selected_option_not_in_presented_list")

            pricing_raw = opt.pricing or {}
            if pricing_raw.get("consumes_contingent"):
                if not acknowledged_contingent:
                    raise ServiceValidationError(
                        "Selected option consumes a limited contingent/voucher; explicit contingent acknowledgment required"
                    )
                if not runtime.allow_contingent_booking:
                    raise ServiceValidationError(
                        "Contingent/voucher bookings are disabled in integration options"
                    )
            is_member_unpriced = bool(pricing_raw.get("member_only_unpriced", False))
            if pricing_raw.get("classification") in ("unknown", "not_available") and not is_member_unpriced:
                raise ServiceValidationError(
                    "Selected option has unknown cost or is unavailable"
                )

            pending_ev = {
                "phase": "preparing",
                "entry_id": entry.entry_id,
                "account_hash": entry.data.get("account_hash"),
                "studio_id": runtime.studio_id,
                "benefit_id": opt.benefit_id,
                "resource_ids": list(opt.resource_ids),
                "item_type": "APPOINTMENT",
                "title": opt.service_name,
                "slot_key": opt.slot_key,
                "service_name": opt.service_name,
                "start": opt.start,
                "end": opt.end,
                "raw_start": opt.raw_start,
                "raw_end": opt.raw_end,
                "exclude_booking_ids": [],
            }
            # Persist BOOKING_IN_PROGRESS + evidence before any provider write (P0.4/D18)
            await runtime.watches.async_set_status(
                fresh_watch.watch_id,
                WatchStatus.BOOKING_IN_PROGRESS,
                reason="selection_booking_in_progress",
                pending_booking=pending_ev,
                now_utc=now_utc,
            )

            try:
                res = await _do_book_appointment(
                    entry,
                    {
                        "club_name": runtime.studio_name,
                        "_watch": fresh_watch,
                        "_context": ctx,
                        "_pricing": pricing_raw,
                        "benefit_id": opt.benefit_id,
                        "service_name": opt.service_name,
                        "start_datetime": opt.raw_start,
                        "end_datetime": opt.raw_end,
                        "acknowledged_cost": pricing_raw.get("amount") or "0.00",
                        "acknowledged_currency": pricing_raw.get("currency"),
                        "acknowledged_contingent": acknowledged_contingent,
                        "acknowledged_member_terms": is_member_unpriced,
                        "acknowledged_terms": True,
                        "confirm": True,
                    },
                    expected_resource_ids=opt.resource_ids,
                )
            except ServiceValidationError as err:
                err_msg = str(err)
                # Pre-write validation failure -> no POST was sent, safe to clear pending_booking
                if "no longer available" in err_msg.lower() or "resource changed" in err_msg.lower():
                    await runtime.watches.async_set_status(
                        fresh_watch.watch_id,
                        WatchStatus.WAITING_FOR_AVAILABILITY,
                        reason="selected_slot_unavailable",
                        pending_booking=None,
                    )
                    await runtime.watches.async_mark_selection_declined(
                        fresh_watch.watch_id, context_id=ctx.context_id
                    )
                    runtime.cuts.async_update_listeners()
                    return {
                        "booked": False,
                        "outcome": "slot_unavailable",
                        "watch_id": fresh_watch.watch_id,
                        "reply_message": (
                            f"⚠️ El hueco de las {opt.local_time_label} ({opt.local_date_label}) "
                            "acaba de desaparecer o cambió de recurso. No he reservado ninguna otra cita; "
                            "sigo buscando."
                        ),
                    }
                await runtime.watches.async_set_status(
                    fresh_watch.watch_id,
                    WatchStatus.AWAITING_SELECTION,
                    reason="selection_validation_rejected",
                    pending_booking=None,
                )
                raise
            except Exception:
                # Possible post-write error: KEEP pending_booking & halt further writes!
                await runtime.watches.async_set_status(
                    fresh_watch.watch_id,
                    WatchStatus.UNKNOWN_RESULT,
                    reason="selection_post_write_error",
                    pending_booking=pending_ev,
                )
                runtime.cuts.async_update_listeners()
                return {
                    "booked": False,
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "watch_id": fresh_watch.watch_id,
                    "reply_message": (
                        "⚠️ No he podido confirmar si Planet Fitness ha registrado la reserva. "
                        "He detenido los nuevos intentos para evitar duplicados y estoy comprobando Mis reservas."
                    ),
                }

            # Persist final outcome INSIDE _write_lock to prevent post-lock race overwriting BOOKED!
            if res.get("confirmed") and res.get("outcome") in ("confirmed", "already_exists"):
                await runtime.watches.async_mark_selection_completed(
                    fresh_watch.watch_id,
                    booking_id=res.get("booking_id"),
                    booked_slot=opt.as_dict(),
                )
                runtime.cuts.refresh_adaptive_interval()
                runtime.cuts.async_update_listeners()
                return {
                    "booked": True,
                    "outcome": res.get("outcome"),
                    "booking_id": res.get("booking_id"),
                    "watch_id": fresh_watch.watch_id,
                    "selected_option": opt.as_dict(),
                    "reply_message": (
                        f"✅ ¡Cita reservada!\n\n"
                        f"✂️ {opt.service_name}\n"
                        f"📍 {runtime.studio_name}\n"
                        f"📅 {opt.local_date_label}\n"
                        f"🕓 {opt.local_time_label}\n\n"
                        "Confirmada en Planet Fitness. He finalizado la búsqueda."
                    ),
                }

            if res.get("outcome") in (
                BookingOutcome.PENDING.value,
                BookingOutcome.WAITING_LIST.value,
            ):
                out_val = str(res["outcome"])
                await runtime.watches.async_set_status(
                    fresh_watch.watch_id,
                    WatchStatus.ACTION_REQUIRED,
                    reason=out_val,
                    pending_booking=pending_ev,
                )
                runtime.cuts.async_update_listeners()
                label_es = (
                    "en lista de espera"
                    if out_val == BookingOutcome.WAITING_LIST.value
                    else "pendiente de confirmación"
                )
                return {
                    "booked": False,
                    "outcome": out_val,
                    "watch_id": fresh_watch.watch_id,
                    "reply_message": (
                        f"⏳ La cita solicitada ha quedado {label_es} en Planet Fitness "
                        "(no confirmada). He detenido nuevos intentos."
                    ),
                }

            if res.get("outcome") == BookingOutcome.REJECTED.value:
                await runtime.watches.async_set_status(
                    fresh_watch.watch_id,
                    WatchStatus.ACTION_REQUIRED,
                    reason=str(res.get("reason") or "rejected"),
                    pending_booking=None,
                )
                runtime.cuts.async_update_listeners()
                return {
                    "booked": False,
                    "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                    "watch_id": fresh_watch.watch_id,
                    "reply_message": f"⚠️ No se pudo confirmar la reserva ({res.get('reason') or res.get('outcome')}).",
                }

            # UNKNOWN_RESULT or unrecognized -> KEEP pending_booking so re-replying cannot double-book!
            await runtime.watches.async_set_status(
                fresh_watch.watch_id,
                WatchStatus.UNKNOWN_RESULT,
                reason=str(res.get("reason") or "unknown_result"),
                pending_booking=pending_ev,
            )
            runtime.cuts.async_update_listeners()
            return {
                "booked": False,
                "outcome": BookingOutcome.UNKNOWN_RESULT.value,
                "watch_id": fresh_watch.watch_id,
                "reply_message": (
                    "⚠️ No he podido confirmar si Planet Fitness ha registrado la reserva. "
                    "He detenido los nuevos intentos para evitar duplicados y estoy comprobando Mis reservas."
                ),
            }

    async def handle_select_watch_slot(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        if call.data.get("confirm") is not True:
            raise ServiceValidationError("confirm=true is required")
        watch = await entry.runtime_data.watches.async_get(call.data["watch_id"])
        if watch is None:
            raise ServiceValidationError(f"Unknown watch_id: {call.data['watch_id']}")
        if (call.data.get("option_index") is None) == (call.data.get("time_hhmm") is None):
            raise ServiceValidationError("Provide exactly one selection")
        candidates = await entry.runtime_data.watches.async_find_open_selections(
            chat_id=call.data["chat_id"]
        )
        contexts = [v.selection_context for v in candidates
                    if v.watch_id == watch.watch_id and v.selection_context is not None
                    and ("context_id" not in call.data or v.selection_context.context_id == call.data["context_id"])]
        if len(contexts) != 1:
            raise ServiceValidationError("selection_context_expired_or_missing")
        ctx = contexts[0]
        return await _execute_watch_selection(
            entry,
            watch,
            requester_id=call.data["requester_id"],
            chat_id=call.data["chat_id"],
            selection_context=ctx,
            option_index=call.data.get("option_index"),
            time_hhmm=call.data.get("time_hhmm"),
            acknowledged_contingent=bool(
                call.data.get("acknowledged_contingent", False)
            ),
        )

    async def handle_handle_reply(call: ServiceCall) -> ServiceResponse:
        """Deterministic 0-LLM local handler for short replies to active Planet Fitness watches."""
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        message_id = call.data.get("message_id")

        parsed = parse_user_reply(call.data["text"])
        if parsed.intent == "unknown":
            return {"handled": False, "action": "pass_to_assistant", "executed": False}

        # Atomically claim message_id under lock BEFORE any awaitable lookup (P0.5 race guard!)
        if not await runtime.watches.async_claim_message_id(message_id):
            return {
                "handled": True,
                "action": "duplicate_ignored",
                "executed": False,
                "reply_message": None,
            }

        # Consume even an ambiguous reply before acting. Otherwise a delayed
        # duplicate could resolve to a different list after a decline or expiry.
        await runtime.watches.async_mark_message_processed(message_id)
        requester_id = str(call.data["requester_id"]).strip()
        chat_id = str(call.data["chat_id"]).strip()
        explicit_wid = call.data.get("watch_id")
        quoted_mid = call.data.get("quoted_message_id")
        offer_ref = parsed.reference

        linked = quoted_mid is not None or offer_ref is not None
        control = parsed.intent in ("cancel_search", "pause_search", "resume_search")
        candidates = await runtime.watches.async_find_open_selections(
            chat_id=chat_id, quoted_message_id=quoted_mid, reference=offer_ref,
        )
        if control and not linked:
            # A paused watch need not have an open selection. Never prefer the
            # only watch with an offer for a generic control command.
            candidates = []
            for item in await runtime.watches.async_list(include_finished=False):
                if not item.get("chat_id") or str(item["chat_id"]).strip() != chat_id:
                    continue
                w = await runtime.watches.async_get(item["watch_id"])
                if w is None or w.is_terminal:
                    continue
                if parsed.intent == "resume_search" and w.status != WatchStatus.PAUSED:
                    continue
                if parsed.intent == "pause_search" and w.status == WatchStatus.PAUSED:
                    continue
                candidates.append(w)
        if explicit_wid is not None:
            candidates = [w for w in candidates if w.watch_id == str(explicit_wid).strip()]

        if not candidates:
            # An unrelated quote should reach the normal conversation. Report
            # stale offers only within the authenticated owner's chat.
            known_quote = False
            if quoted_mid and quoted_mid.strip():
                for item in await runtime.watches.async_list(include_finished=True):
                    if item.get("chat_id") != chat_id or item.get("requester_id") != requester_id:
                        continue
                    w = await runtime.watches.async_get(item["watch_id"])
                    if w and any(
                        ctx and ctx.message_id == quoted_mid.strip()
                        for ctx in (w.selection_context, *w.selection_history)
                    ):
                        known_quote = True
                        break
            if known_quote or offer_ref:
                return {
                    "handled": True,
                    "action": "offer_unavailable",
                    "executed": False,
                    "reply_message": (
                        "La oferta ha caducado o no coincide con una lista activa. "
                        "No he realizado ninguna reserva. Elige una oferta vigente."
                    ),
                }
            return {"handled": False, "action": "no_active_context", "executed": False}

        # Require exact stripped matching requester_id (never let non-owners mutate!)
        owned = [
            w
            for w in candidates
            if w.requester_id and w.requester_id.strip() == requester_id
        ]
        if not owned:
            return {
                "handled": True,
                "action": "unauthorized_requester",
                "executed": False,
                "reply_message": None,
            }

        if len(owned) > 1:
            labels = "\n".join(
                (
                    f"- [{w.selection_context.reference}] {w.label} "
                    f"({w.selection_context.options[0].local_date_label} "
                    f"{w.selection_context.options[0].local_time_label})"
                    if w.selection_context and w.selection_context.options
                    else f"- {w.label} ({_format_date_es(w.start_date)} {w.time_from}-{w.time_to})"
                )
                for w in owned[:5]
            )
            return {
                "handled": True,
                "action": "ambiguous_watch",
                "executed": False,
                "reply_message": (
                    "Hay varias listas o búsquedas abiertas pendientes de respuesta. "
                    "Cita el mensaje exacto o responde con la referencia (p. ej. «P1 1»):\n"
                    f"{labels}"
                ),
            }

        watch = owned[0]

        if parsed.intent == "cancel_search":
            try:
                await runtime.watches.async_cancel(watch.watch_id)
            except ValueError as err:
                return {
                    "handled": True,
                    "action": "cancel_rejected",
                    "watch_id": watch.watch_id,
                    "executed": False,
                    "reply_message": f"⚠️ No se puede cancelar ahora: {err}",
                }
            runtime.cuts.refresh_adaptive_interval()
            runtime.cuts.async_update_listeners()
            return {
                "handled": True,
                "action": "watch_canceled",
                "watch_id": watch.watch_id,
                "executed": True,
                "reply_message": (
                    f"🛑 He cancelado la búsqueda «{watch.label}». "
                    "No se ha modificado ninguna reserva real."
                ),
            }
        if parsed.intent == "pause_search":
            try:
                await runtime.watches.async_pause(watch.watch_id)
            except ValueError as err:
                return {
                    "handled": True,
                    "action": "pause_rejected",
                    "watch_id": watch.watch_id,
                    "executed": False,
                    "reply_message": f"⚠️ No se puede pausar ahora: {err}",
                }
            runtime.cuts.refresh_adaptive_interval()
            runtime.cuts.async_update_listeners()
            return {
                "handled": True,
                "action": "watch_paused",
                "watch_id": watch.watch_id,
                "executed": True,
                "reply_message": f"⏸️ He pausado la búsqueda «{watch.label}».",
            }
        if parsed.intent == "resume_search":
            try:
                await runtime.watches.async_resume(watch.watch_id)
            except ValueError as err:
                return {
                    "handled": True,
                    "action": "resume_rejected",
                    "watch_id": watch.watch_id,
                    "executed": False,
                    "reply_message": f"⚠️ No se puede reanudar la búsqueda: {err}",
                }
            await runtime.cuts.async_trigger_watch_check_if_stale()
            return {
                "handled": True,
                "action": "watch_resumed",
                "watch_id": watch.watch_id,
                "executed": True,
                "reply_message": f"▶️ He reanudado la búsqueda «{watch.label}».",
            }
        if parsed.intent == "decline_continue":
            ctx_id = watch.selection_context.context_id if watch.selection_context else None
            await runtime.watches.async_mark_selection_declined(
                watch.watch_id, context_id=ctx_id
            )
            runtime.cuts.async_update_listeners()
            return {
                "handled": True,
                "action": "selection_declined",
                "watch_id": watch.watch_id,
                "executed": True,
                "reply_message": (
                    f"👍 Descartadas las opciones actuales. Sigo vigilando «{watch.label}»."
                ),
            }

        ctx = watch.selection_context
        now_utc = datetime.now(UTC)
        if ctx is None or not ctx.is_open(now_utc):
            return {"handled": False, "action": "no_selection_options", "executed": False}

        chosen_idx: int | None = None
        chosen_hhmm: str | None = None
        if parsed.intent == "confirm_single":
            if len(ctx.options) == 1:
                chosen_idx = ctx.options[0].index
            else:
                return {
                    "handled": True,
                    "action": "clarification_required",
                    "watch_id": watch.watch_id,
                    "executed": False,
                    "reply_message": (
                        f"Hay {len(ctx.options)} citas disponibles. "
                        "Indícame el número (1, 2...) o la hora exacta que prefieres."
                    ),
                }
        else:
            matches = []
            if parsed.intent in ("select_first", "select_last"):
                first = parsed.intent == "select_first"
                if "mas " in parsed.raw_normalized:
                    # Preference order and chronological order can differ.
                    instants = [datetime.fromisoformat(o.start) for o in ctx.options]
                    target = (min if first else max)(instants)
                    matches = [o for o in ctx.options if datetime.fromisoformat(o.start) == target]
                else:
                    chosen_idx = ctx.options[0 if first else -1].index
            elif parsed.intent == "select_index":
                chosen_idx = parsed.index
            elif parsed.intent == "select_time":
                assert parsed.time_hhmm is not None
                matches = ctx.options_matching_hhmm(parsed.time_hhmm, parsed.alternative_time)
                if not matches:
                    chosen_hhmm = parsed.time_hhmm

            if len(matches) > 1:
                opts_desc = "\n".join(
                    f"- {o.index}. {o.local_date_label} · {o.local_time_label} ({o.service_name})"
                    for o in matches
                )
                return {
                    "handled": True,
                    "action": "clarification_required",
                    "watch_id": watch.watch_id,
                    "executed": False,
                    "reply_message": (
                        f"Hay {len(matches)} citas que coinciden. "
                        f"Indícame la referencia {ctx.reference} y el número que prefieres:\n{opts_desc}"
                    ),
                }
            if matches:
                chosen_idx = matches[0].index

        try:
            sel_res = await _execute_watch_selection(
                entry,
                watch,
                requester_id=requester_id,
                chat_id=chat_id,
                selection_context=ctx,
                option_index=chosen_idx,
                time_hhmm=chosen_hhmm,
                alternative_time=parsed.alternative_time,
                acknowledged_contingent=bool(
                    call.data.get("acknowledged_contingent", False)
                ),
            )
        except ServiceValidationError as err:
            return {
                "handled": True,
                "action": "selection_rejected",
                "watch_id": watch.watch_id,
                "executed": False,
                "reason": str(err),
                "reply_message": "No he podido reservar esa opción. Comprueba la oferta y los permisos.",
            }
        return {
            "handled": True,
            "action": "slot_selected",
            "executed": bool(sel_res.get("booked")),
            **sel_res,
        }

    _bind_auto_book_callbacks()
    if already_registered:
        return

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
        SERVICE_GET_WATCH,
        handle_get_watch,
        schema=GET_WATCH_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE_WATCH,
        handle_update_watch,
        schema=UPDATE_WATCH_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PAUSE_WATCH,
        handle_pause_watch,
        schema=WATCH_ID_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESUME_WATCH,
        handle_resume_watch,
        schema=WATCH_ID_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CANCEL_WATCH,
        handle_cancel_watch,
        schema=CANCEL_WATCH_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CANCEL_ALL_WATCHES,
        handle_cancel_all_watches,
        schema=CANCEL_ALL_WATCHES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_WATCH_MATCHES,
        handle_get_watch_matches,
        schema=WATCH_ID_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SELECT_WATCH_SLOT,
        handle_select_watch_slot,
        schema=SELECT_WATCH_SLOT_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_AUTHORIZE_AUTO_BOOKING,
        handle_authorize_auto_booking,
        schema=AUTHORIZE_AUTO_BOOK_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REVOKE_AUTO_BOOKING,
        handle_revoke_auto_booking,
        schema=REVOKE_AUTO_BOOK_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_WATCH_HISTORY,
        handle_get_watch_history,
        schema=GET_WATCH_HISTORY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_HANDLE_REPLY,
        handle_handle_reply,
        schema=HANDLE_REPLY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST_NOTIFICATIONS,
        handle_list_notifications,
        schema=LIST_NOTIFICATIONS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ACKNOWLEDGE_NOTIFICATION,
        handle_acknowledge_notification,
        schema=ACKNOWLEDGE_NOTIFICATION_SCHEMA,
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
        SERVICE_GET_WATCH,
        SERVICE_UPDATE_WATCH,
        SERVICE_PAUSE_WATCH,
        SERVICE_RESUME_WATCH,
        SERVICE_CANCEL_WATCH,
        SERVICE_CANCEL_ALL_WATCHES,
        SERVICE_GET_WATCH_MATCHES,
        SERVICE_SELECT_WATCH_SLOT,
        SERVICE_AUTHORIZE_AUTO_BOOKING,
        SERVICE_REVOKE_AUTO_BOOKING,
        SERVICE_GET_WATCH_HISTORY,
        SERVICE_HANDLE_REPLY,
        SERVICE_LIST_NOTIFICATIONS,
        SERVICE_ACKNOWLEDGE_NOTIFICATION,
    ):
        if hass.services.has_service(DOMAIN, svc):
            hass.services.async_remove(DOMAIN, svc)
