"""Services for Planet Fitness España (read queries & strictly guarded bookings)."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime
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
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DEFAULT_HORIZON_DAYS,
    DOMAIN,
    MAX_HORIZON_DAYS,
    MIN_HORIZON_DAYS,
    SERVICE_BOOK_APPOINTMENT,
    SERVICE_BOOK_CLASS,
    SERVICE_CANCEL_BOOKING,
    SERVICE_CHECK_AVAILABILITY,
    SERVICE_LIST_BOOKINGS,
)
from .coordinator import (
    PlanetFitnessConfigEntry,
    PlanetFitnessRuntimeData,
    _apply_slot_filter,
)
from .models import SlotFilter, parse_magicline_datetime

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
    }
)

LIST_BOOKINGS_SCHEMA = vol.Schema(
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
        vol.Required("acknowledged_cost"): vol.Coerce(float),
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
        vol.Optional("waiting_list", default=False): cv.boolean,
        vol.Required("acknowledged_terms"): cv.boolean,
        vol.Required("confirm"): cv.boolean,
    }
)

CANCEL_BOOKING_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Required("booking_id"): cv.string,
        vol.Required("confirm"): cv.boolean,
    }
)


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


async def async_register_services(hass: HomeAssistant) -> None:
    """Register domain-level Planet Fitness España services once."""
    if hass.services.has_service(DOMAIN, SERVICE_CHECK_AVAILABILITY):
        return

    async def handle_check_availability(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        horizon_days: int = call.data["horizon_days"]
        raw_start = call.data.get("start_date")
        start_day: date | None = None
        if raw_start:
            try:
                start_day = date.fromisoformat(raw_start)
            except ValueError as err:
                raise ServiceValidationError(
                    "start_date must be YYYY-MM-DD"
                ) from err

        benefit_ids = (
            [int(call.data["benefit_id"])]
            if call.data.get("benefit_id") is not None
            else (
                list(runtime.cuts.benefit_ids)
                or sorted((runtime.cuts.data or {}).keys())
            )
        )
        if not benefit_ids:
            discovered = await runtime.client.async_get_benefits(runtime.studio_id)
            benefit_ids = [b.benefit_id for b in discovered]

        studio_detail = (
            runtime.club.data.detail if runtime.club.data else None
        )
        req_filter = SlotFilter(
            weekdays=tuple(call.data.get("weekdays") or ALL_WEEKDAYS),
            time_from=str(call.data.get("time_from") or DEFAULT_CUTS_TIME_FROM),
            time_to=str(call.data.get("time_to") or DEFAULT_CUTS_TIME_TO),
        )
        services_out: list[dict[str, Any]] = []
        for bid in benefit_ids:
            try:
                raw_avail = await runtime.client.async_get_benefit_availability(
                    runtime.studio_id,
                    bid,
                    horizon_days=horizon_days,
                    studio_detail=studio_detail,
                    start_day=start_day,
                )
            except PlanetFitnessError as err:
                raise HomeAssistantError(f"Error checking availability: {err}") from err
            avail = _apply_slot_filter(raw_avail, req_filter)
            services_out.append(
                {
                    "benefit_id": avail.benefit_id,
                    "service_name": avail.benefit_name,
                    "status": avail.status.value,
                    "available": avail.available,
                    "slots_count": len(avail.slots),
                    "total_unfiltered_slots": avail.total_unfiltered_slots,
                    "active_filter": avail.active_filter,
                    "booking_portal_link": avail.booking_url,
                    "cost_amount": avail.cost_amount,
                    "cost_currency": avail.cost_currency,
                    "next_slot": (
                        {
                            "start": avail.next_available_slot.start.isoformat(),
                            "end": avail.next_available_slot.end.isoformat(),
                            "raw_start": avail.next_available_slot.raw_start,
                            "raw_end": avail.next_available_slot.raw_end,
                        }
                        if avail.next_available_slot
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
                        for s in avail.slots[:25]
                    ],
                }
            )

        return {
            "club_name": runtime.studio_name,
            "horizon_days": horizon_days,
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
                    "title": b.title,
                    "item_type": b.item_type,
                    "start": b.start.isoformat(),
                    "end": b.end.isoformat(),
                    "club_name": b.studio_name,
                    "status": b.status,
                    "cancelable": b.cancelable,
                }
                for b in bookings
            ],
        }

    async def handle_book_appointment(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)

        if not call.data["confirm"] or not call.data["acknowledged_terms"]:
            raise ServiceValidationError(
                "Both confirm=true and acknowledged_terms=true are required"
            )
        if call.data["club_name"].strip().lower() != runtime.studio_name.strip().lower():
            raise ServiceValidationError(
                f"club_name mismatch: expected '{runtime.studio_name}'"
            )

        benefit_id = int(call.data["benefit_id"])
        req_start = parse_magicline_datetime(call.data["start_datetime"])
        req_end = parse_magicline_datetime(call.data["end_datetime"])
        if not req_start or not req_end:
            raise ServiceValidationError("Invalid start_datetime or end_datetime")

        async with _write_lock(entry.entry_id):
            # 1. Re-validate live availability, service name, and cost before booking
            avail = await runtime.client.async_get_benefit_availability(
                runtime.studio_id,
                benefit_id,
                horizon_days=7,
                studio_detail=runtime.club.data.detail if runtime.club.data else None,
                start_day=req_start.date(),
            )
            if (
                call.data["service_name"].strip().lower()
                != avail.benefit_name.strip().lower()
            ):
                raise ServiceValidationError(
                    f"service_name mismatch: expected '{avail.benefit_name}'"
                )
            expected_cost = float(avail.cost_amount or 0.0)
            if abs(float(call.data["acknowledged_cost"]) - expected_cost) > 0.01:
                raise ServiceValidationError(
                    f"acknowledged_cost mismatch: expected {expected_cost}"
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

            # 2. Prevent duplicate booking if already present in Mis reservas
            existing = await runtime.client.async_get_bookings()
            duplicate = _find_matching_booking(existing, req_start, req_end)
            if duplicate is not None:
                return {
                    "confirmed": True,
                    "already_booked": True,
                    "booking_id": duplicate.booking_id,
                    "start": duplicate.start.isoformat(),
                    "end": duplicate.end.isoformat(),
                }

            # 3. Execute non-retried booking and verify in Mis reservas
            write_err: Exception | None = None
            try:
                await runtime.client.async_book_single_appointment(
                    studio_id=slot.studio_id,
                    benefit_id=benefit_id,
                    start_datetime=slot.raw_start,
                    end_datetime=slot.raw_end,
                    resource_ids=list(slot.resource_ids),
                )
            except PlanetFitnessError as err:
                write_err = err

            # Always reconcile against Mis reservas before claiming success or failure
            after = await runtime.client.async_get_bookings()
            confirmed = _find_matching_booking(after, req_start, req_end)
            if runtime.bookings is not None:
                await runtime.bookings.async_request_refresh()
            await runtime.cuts.async_request_refresh()

            if confirmed is not None:
                return {
                    "confirmed": True,
                    "already_booked": False,
                    "booking_id": confirmed.booking_id,
                    "service_name": avail.benefit_name,
                    "club_name": runtime.studio_name,
                    "start": confirmed.start.isoformat(),
                    "end": confirmed.end.isoformat(),
                }

            if write_err is not None:
                raise HomeAssistantError(
                    f"Booking not confirmed in Mis reservas: {write_err}"
                ) from write_err
            raise HomeAssistantError(
                "Booking response was not confirmed in Mis reservas"
            )

    async def handle_book_class(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)

        if not call.data["confirm"] or not call.data["acknowledged_terms"]:
            raise ServiceValidationError(
                "Both confirm=true and acknowledged_terms=true are required"
            )
        if call.data["club_name"].strip().lower() != runtime.studio_name.strip().lower():
            raise ServiceValidationError(
                f"club_name mismatch: expected '{runtime.studio_name}'"
            )

        course_id = int(call.data["course_id"])
        async with _write_lock(entry.entry_id):
            courses = await runtime.client.async_get_courses(runtime.studio_id)
            target = next((c for c in courses if c.course_id == course_id), None)
            if target is None or target.canceled:
                raise ServiceValidationError(
                    "Requested class was not found or has been canceled"
                )
            if (
                call.data["class_name"].strip().lower()
                != target.name.strip().lower()
            ):
                raise ServiceValidationError(
                    f"class_name mismatch: expected '{target.name}'"
                )

            write_err: Exception | None = None
            try:
                await runtime.client.async_book_course(
                    course_appointment_id=course_id,
                    waiting_list=bool(call.data["waiting_list"]),
                )
            except PlanetFitnessError as err:
                write_err = err

            after = await runtime.client.async_get_bookings()
            confirmed = _find_matching_booking(after, target.start, target.end)
            if runtime.bookings is not None:
                await runtime.bookings.async_request_refresh()
            await runtime.courses.async_request_refresh()

            if confirmed is not None:
                return {
                    "confirmed": True,
                    "booking_id": confirmed.booking_id,
                    "class_name": target.name,
                    "start": confirmed.start.isoformat(),
                    "end": confirmed.end.isoformat(),
                }
            if write_err is not None:
                raise HomeAssistantError(
                    f"Class booking not confirmed in Mis reservas: {write_err}"
                ) from write_err
            raise HomeAssistantError(
                "Class booking was not confirmed in Mis reservas"
            )

    async def handle_cancel_booking(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry(hass, call.data.get("entry_id"))
        runtime = entry.runtime_data
        _require_writes_enabled(runtime)

        if not call.data["confirm"]:
            raise ServiceValidationError("confirm=true is required to cancel a booking")

        booking_id = call.data["booking_id"].strip()
        async with _write_lock(entry.entry_id):
            # 1. Verify ownership in Mis reservas
            bookings = await runtime.client.async_get_bookings()
            target = next((b for b in bookings if b.booking_id == booking_id), None)
            if target is None:
                raise ServiceValidationError(
                    "Booking not found in this member's Mis reservas"
                )

            # 2. Check cancellation policy if numeric_id is known
            if target.numeric_id is not None:
                rule = await runtime.client.async_get_cancellation_rule(
                    target.numeric_id
                )
                if not rule.can_cancel:
                    raise ServiceValidationError(
                        "Cancellation deadline has passed for this booking"
                    )

            # 3. Execute non-retried cancellation and verify removal in Mis reservas
            write_err: Exception | None = None
            try:
                await runtime.client.async_cancel_booking(
                    target.booking_id, target.numeric_id
                )
            except PlanetFitnessError as err:
                write_err = err

            after = await runtime.client.async_get_bookings()
            still_present = any(b.booking_id == booking_id for b in after)
            if runtime.bookings is not None:
                await runtime.bookings.async_request_refresh()
            await runtime.cuts.async_request_refresh()

            if not still_present:
                return {
                    "confirmed": True,
                    "booking_id": booking_id,
                    "title": target.title,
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
        SERVICE_BOOK_APPOINTMENT,
        SERVICE_BOOK_CLASS,
        SERVICE_CANCEL_BOOKING,
    ):
        if hass.services.has_service(DOMAIN, svc):
            hass.services.async_remove(DOMAIN, svc)


def _find_matching_booking(bookings, start: datetime, end: datetime):
    for booking in bookings:
        if booking.start == start and booking.end == end:
            return booking
    return None
