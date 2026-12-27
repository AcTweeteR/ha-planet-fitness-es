"""Calendar entities separating club classes and personal bookings."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import (
    BookingsCoordinator,
    CoursesCoordinator,
    PlanetFitnessConfigEntry,
)
from .entity import PlanetFitnessEntity
from .models import parse_zone


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlanetFitnessConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up separate calendars for club classes and member bookings."""
    runtime = entry.runtime_data
    entities: list[CalendarEntity] = [
        ClubCoursesCalendar(runtime.courses, entry),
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
        events: list[CalendarEvent] = []
        for session in self.coordinator.data or []:
            if session.end > start_date and session.start < end_date:
                events.append(_course_to_event(session))
        return events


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
            if booking.end > now:
                return _booking_to_event(booking)
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        events: list[CalendarEvent] = []
        for booking in self.coordinator.data or []:
            if booking.end > start_date and booking.start < end_date:
                events.append(_booking_to_event(booking))
        return events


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
