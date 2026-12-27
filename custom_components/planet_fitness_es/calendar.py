"""Calendar entities separating club classes, personal bookings, and PF Cuts slots."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import (
    BookingsCoordinator,
    CoursesCoordinator,
    CutsCoordinator,
    PlanetFitnessConfigEntry,
)
from .entity import PlanetFitnessEntity
from .models import BookingStatus, parse_zone


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlanetFitnessConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up separate calendars for club classes, member bookings, and PF Cuts."""
    runtime = entry.runtime_data
    entities: list[CalendarEntity] = [
        ClubCoursesCalendar(runtime.courses, entry),
        CutsSlotsCalendar(runtime.cuts, entry),
    ]
    if runtime.bookings is not None:
        entities.append(MemberBookingsCalendar(runtime.bookings, entry))
    async_add_entities(entities)


class ClubCoursesCalendar(PlanetFitnessEntity, CalendarEntity):
    """Calendar showing scheduled group classes for the club."""

    _attr_translation_key = "club_classes"

    def __init__(
        self, coordinator: CoursesCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "classes_calendar")

    @property
    def event(self) -> CalendarEvent | None:
        now = datetime.now(parse_zone(self.coordinator.zone_id))
        for session in self.coordinator.data or []:
            if not session.canceled and session.end > now:
                return _course_to_event(session)
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        return [
            _course_to_event(session)
            for session in self.coordinator.data or []
            if session.end > start_date and session.start < end_date
        ]


class CutsSlotsCalendar(PlanetFitnessEntity, CalendarEntity):
    """Optional calendar exposing available PF Cuts slots (disabled by default)."""

    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "cuts_slots"

    def __init__(
        self, coordinator: CutsCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "cuts_slots_calendar")

    def _all_events(self) -> list[CalendarEvent]:
        data = self.coordinator.data
        if not isinstance(data, dict):
            return []
        events: list[CalendarEvent] = []
        for avail in data.values():
            for slot in avail.slots:
                desc = f"Reservar en portal oficial: {avail.booking_url}"
                if slot.resource_label:
                    desc = f"Profesional: {slot.resource_label}\n{desc}"
                events.append(
                    CalendarEvent(
                        start=slot.start,
                        end=slot.end,
                        summary=avail.benefit_name,
                        description=desc,
                        location=self.coordinator.studio_name,
                    )
                )
        return sorted(events, key=lambda e: e.start)

    @property
    def event(self) -> CalendarEvent | None:
        now = datetime.now(parse_zone(self.coordinator.zone_id))
        for ev in self._all_events():
            if ev.end > now:
                return ev
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        return [
            ev
            for ev in self._all_events()
            if ev.end > start_date and ev.start < end_date
        ]


class MemberBookingsCalendar(PlanetFitnessEntity, CalendarEntity):
    """Calendar showing only the authenticated member's own bookings (Mis reservas)."""

    _attr_translation_key = "member_bookings"

    def __init__(
        self, coordinator: BookingsCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "bookings_calendar")

    @property
    def event(self) -> CalendarEvent | None:
        now = datetime.now(parse_zone(self.coordinator.zone_id))
        for booking in self.coordinator.data or []:
            if (
                booking.end > now
                and booking.booking_status != BookingStatus.CANCELED
            ):
                return _booking_to_event(booking)
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        return [
            _booking_to_event(booking)
            for booking in self.coordinator.data or []
            if booking.booking_status != BookingStatus.CANCELED
            and booking.end > start_date
            and booking.start < end_date
        ]


def _course_to_event(session) -> CalendarEvent:
    summary = f"[Cancelada] {session.name}" if session.canceled else session.name
    parts: list[str] = []
    if session.description:
        parts.append(session.description)
    if session.booked_participants is not None and session.max_participants is not None:
        parts.append(
            f"Plazas: {session.booked_participants}/{session.max_participants}"
        )
    return CalendarEvent(
        start=session.start,
        end=session.end,
        summary=summary,
        description="\n".join(parts) if parts else None,
        location=session.studio_name,
    )


def _booking_to_event(booking) -> CalendarEvent:
    return CalendarEvent(
        start=booking.start,
        end=booking.end,
        summary=booking.title,
        description=f"Tipo: {booking.item_type} · Estado: {booking.status}",
        location=booking.studio_name,
    )
