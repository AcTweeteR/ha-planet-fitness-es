"""Sensor entities for Planet Fitness España."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, ClassVar

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time

from .coordinator import (
    AttendanceCoordinator,
    BookingsCoordinator,
    ClubCoordinator,
    CoursesCoordinator,
    CutsCoordinator,
    PlanetFitnessConfigEntry,
)
from .entity import PlanetFitnessEntity
from .hours import build_club_hours
from .models import (
    BenefitAvailability,
    BookingStatus,
    OccupancyLevel,
    SlotAvailabilityStatus,
    parse_zone,
)
from .trend import (
    compare_to_historic,
    find_best_window,
    find_quietest_hour,
    upcoming_expected_hours,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlanetFitnessConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Planet Fitness España sensor entities."""
    runtime = entry.runtime_data
    entities: list[SensorEntity] = [
        ClubOccupancyPercentSensor(runtime.club, entry),
        ClubOccupancyLevelSensor(runtime.club, entry),
        ClubActiveCheckinsSensor(runtime.club, entry),
        ClubNextHoursChangeSensor(runtime.club, entry),
        ClubTodayHoursSensor(runtime.club, entry),
        ClubNextClassSensor(runtime.courses, entry),
        CutsLastUpdateSensor(runtime.cuts, entry),
        ActiveWatchesSensor(runtime.cuts, entry),
    ]

    benefit_ids = sorted((runtime.cuts.data or {}).keys()) or list(
        runtime.cuts.benefit_ids
    )
    for benefit_id in benefit_ids:
        entities.extend(
            [
                CutsNextSlotSensor(runtime.cuts, entry, benefit_id),
                CutsSlotCountSensor(runtime.cuts, entry, benefit_id),
                CutsStatusSensor(runtime.cuts, entry, benefit_id),
            ]
        )

    if runtime.is_member_mode:
        entities.append(MembershipPlanSensor(runtime.club, entry))

    if runtime.bookings is not None:
        entities.extend(
            [
                MemberNextBookingSensor(runtime.bookings, entry),
                MemberBookingsCountSensor(runtime.bookings, entry),
            ]
        )

    if runtime.attendance is not None:
        entities.extend(
            [
                AttendanceVisitsWeekSensor(runtime.attendance, entry),
                AttendanceVisits30dSensor(runtime.attendance, entry),
                AttendanceVisitsYearSensor(runtime.attendance, entry),
                AttendanceWeeklyStreakSensor(runtime.attendance, entry),
                AttendanceLastVisitSensor(runtime.attendance, entry),
                AttendanceDaysSinceVisitSensor(runtime.attendance, entry),
            ]
        )

    async_add_entities(entities)


class _ScheduledHoursEntity(PlanetFitnessEntity, SensorEntity):
    """Mixin that refreshes local-clock hours sensors right at open/close boundaries."""

    def __init__(
        self,
        coordinator: ClubCoordinator,
        entry: PlanetFitnessConfigEntry,
        suffix: str,
    ) -> None:
        super().__init__(coordinator, entry, suffix)
        self._unsub_boundary: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._schedule_next_boundary()

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_boundary()
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_next_boundary()
        super()._handle_coordinator_update()

    @callback
    def _cancel_boundary(self) -> None:
        if self._unsub_boundary is not None:
            self._unsub_boundary()
            self._unsub_boundary = None

    @callback
    def _schedule_next_boundary(self) -> None:
        self._cancel_boundary()
        snap = self.coordinator.data
        if not snap or self.hass is None:
            return
        tz = parse_zone(snap.detail.zone_id)
        hours = build_club_hours(
            snap.detail.opening_hours, snap.detail.closing_periods
        )
        nxt = hours.next_change(datetime.now(tz))
        if nxt is not None:
            self._unsub_boundary = async_track_point_in_time(
                self.hass,
                self._on_boundary_reached,
                nxt + timedelta(seconds=1),
            )

    @callback
    def _on_boundary_reached(self, _now: datetime) -> None:
        self._unsub_boundary = None
        self._schedule_next_boundary()
        self.async_write_ha_state()


class _CutsBenefitSensor(PlanetFitnessEntity, SensorEntity):
    """Base sensor for one monitored PF Cuts service."""

    def __init__(
        self,
        coordinator: CutsCoordinator,
        entry: PlanetFitnessConfigEntry,
        benefit_id: int,
        suffix: str,
    ) -> None:
        super().__init__(coordinator, entry, f"benefit_{benefit_id}_{suffix}")
        self._benefit_id = benefit_id

    @property
    def _availability(self) -> BenefitAvailability | None:
        data = self.coordinator.data
        if not isinstance(data, dict):
            return None
        return data.get(self._benefit_id)

    @property
    def available(self) -> bool:
        return super().available and self._availability is not None

    @property
    def _service_label(self) -> str:
        avail = self._availability
        return avail.benefit_name if avail else f"Servicio {self._benefit_id}"


class CutsNextSlotSensor(_CutsBenefitSensor):
    """Timestamp of the next available PF Cuts appointment slot."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:content-cut"
    _attr_translation_key = "cuts_next_slot"

    def __init__(
        self,
        coordinator: CutsCoordinator,
        entry: PlanetFitnessConfigEntry,
        benefit_id: int,
    ) -> None:
        super().__init__(coordinator, entry, benefit_id, "next_slot")
        self._attr_translation_placeholders = {"service": self._service_label}

    @property
    def native_value(self) -> datetime | None:
        avail = self._availability
        if not avail or not avail.next_available_slot:
            return None
        return avail.next_available_slot.start

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        avail = self._availability
        if not avail:
            return {}
        zone_id = (
            self.coordinator.zone_id
            if isinstance(self.coordinator, CutsCoordinator)
            else "Europe/Madrid"
        )
        today = datetime.now(parse_zone(zone_id)).date()
        tomorrow = today + timedelta(days=1)
        d7 = today + timedelta(days=6)
        d14 = today + timedelta(days=13)
        return {
            "service_name": avail.benefit_name,
            "benefit_id": avail.benefit_id,
            "status": avail.status.value,
            "slots_in_window": len(avail.slots),
            "slots_today": sum(1 for s in avail.slots if s.start.date() == today),
            "slots_tomorrow": sum(
                1 for s in avail.slots if s.start.date() == tomorrow
            ),
            "slots_next_7d": sum(
                1 for s in avail.slots if today <= s.start.date() <= d7
            ),
            "slots_next_14d": sum(
                1 for s in avail.slots if today <= s.start.date() <= d14
            ),
            "total_unfiltered_slots": (
                avail.total_unfiltered_slots
                if avail.total_unfiltered_slots is not None
                else len(avail.slots)
            ),
            "active_filter": avail.active_filter,
            "horizon_days": avail.horizon_days,
            "duration_minutes": avail.duration_minutes,
            "pricing": avail.pricing.as_dict(),
            "booking_portal_link": avail.booking_url,
            "next_slots": [
                {
                    "start": s.start.isoformat(),
                    "end": s.end.isoformat(),
                    "resource_ids": list(s.resource_ids),
                }
                for s in avail.slots[:10]
            ],
        }


class CutsSlotCountSensor(_CutsBenefitSensor):
    """Number of available PF Cuts slots in the configured horizon."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:calendar-clock"
    _attr_translation_key = "cuts_slot_count"

    def __init__(
        self,
        coordinator: CutsCoordinator,
        entry: PlanetFitnessConfigEntry,
        benefit_id: int,
    ) -> None:
        super().__init__(coordinator, entry, benefit_id, "slot_count")
        self._attr_translation_placeholders = {"service": self._service_label}

    @property
    def native_value(self) -> int | None:
        avail = self._availability
        if not avail:
            return None
        return len(avail.slots)


class CutsStatusSensor(_CutsBenefitSensor):
    """Explicit state classification for PF Cuts agenda availability."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_icon = "mdi:calendar-check"
    _attr_options: ClassVar[list[str]] = [s.value for s in SlotAvailabilityStatus]
    _attr_translation_key = "cuts_status"

    def __init__(
        self,
        coordinator: CutsCoordinator,
        entry: PlanetFitnessConfigEntry,
        benefit_id: int,
    ) -> None:
        super().__init__(coordinator, entry, benefit_id, "status")
        self._attr_translation_placeholders = {"service": self._service_label}

    @property
    def native_value(self) -> str | None:
        avail = self._availability
        return avail.status.value if avail else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        avail = self._availability
        if not avail:
            return {}
        return {
            "service_name": avail.benefit_name,
            "booking_portal_link": avail.booking_url,
            "usable": avail.usable,
        }


class CutsLastUpdateSensor(PlanetFitnessEntity, SensorEntity):
    """Diagnostic timestamp of the last successful PF Cuts check."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:update"
    _attr_translation_key = "cuts_last_update"

    def __init__(
        self, coordinator: CutsCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "cuts_last_update")

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_successful_update


class ActiveWatchesSensor(PlanetFitnessEntity, SensorEntity):
    """Number and privacy-safe summary of active autonomous PF Cuts watches."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:radar"
    _attr_translation_key = "active_watches"

    def __init__(
        self, coordinator: CutsCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "active_watches")

    @property
    def native_value(self) -> int:
        if self.coordinator._watches is None:
            return 0
        return self.coordinator._watches.active_count

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator._watches is None:
            return {
                "active_watches_count": 0,
                "watches": [],
                "recent_activity": [],
                "poll_interval_minutes": self.coordinator.effective_poll_interval_minutes,
            }
        snap = self.coordinator._watches.snapshot_public_summary()
        snap["poll_interval_minutes"] = self.coordinator.effective_poll_interval_minutes
        snap["adaptive_polling"] = self.coordinator.adaptive_polling
        return snap


class ClubOccupancyPercentSensor(PlanetFitnessEntity, SensorEntity):
    """Current club occupancy percentage (only when revealed by the club)."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:account-group"
    _attr_translation_key = "club_occupancy_percent"

    def __init__(
        self, coordinator: ClubCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "occupancy_percent")

    @property
    def native_value(self) -> int | None:
        snap = self.coordinator.data
        if not snap or not snap.occupancy.revealed:
            return None
        return snap.occupancy.current_percentage

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        snap = self.coordinator.data
        if not snap:
            return {}
        occ = snap.occupancy
        tz = parse_zone(snap.detail.zone_id)
        now_local = datetime.now(tz)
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
        trend = self.coordinator.occupancy_trend
        historic_cur = next(
            (h.percentage for h in historic_today if h.hour == now_local.hour), None
        )
        if not occ.revealed:
            data_status = "not_published"
        elif occ.level == OccupancyLevel.CLOSED:
            data_status = "closed"
        elif occ.current_percentage is not None:
            data_status = "live"
        else:
            data_status = "unavailable"
        return {
            "revealed": occ.revealed,
            "data_status": data_status,
            "level": occ.level.value,
            "low_limit_percent": occ.low_limit,
            "normal_limit_percent": occ.normal_limit,
            "historic_current_hour_percentage": historic_cur,
            "trend": trend.direction.value if trend and trend.established else None,
            "trend_gradient_per_hour": (
                trend.gradient_per_hour if trend and trend.established else None
            ),
            "vs_historic_delta": (
                comparison.delta_percentage if comparison else None
            ),
            "vs_historic_status": comparison.status if comparison else None,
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
            "today_hourly": [
                {
                    "hour": h.hour,
                    "percentage": h.percentage,
                    "current": h.is_current,
                    "observed": h.observed,
                }
                for h in occ.today_hourly
                if h.observed
            ],
            "historic_days_available": sorted(occ.historic_weekday_hourly.keys()),
        }


class ClubOccupancyLevelSensor(PlanetFitnessEntity, SensorEntity):
    """Club occupancy category (low/normal/high/very_high/closed/not_published)."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_icon = "mdi:gauge"
    _attr_options: ClassVar[list[str]] = [lvl.value for lvl in OccupancyLevel]
    _attr_translation_key = "club_occupancy_level"

    def __init__(
        self, coordinator: ClubCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "occupancy_level")

    @property
    def native_value(self) -> str | None:
        snap = self.coordinator.data
        return snap.occupancy.level.value if snap else None


class ClubActiveCheckinsSensor(PlanetFitnessEntity, SensorEntity):
    """Active check-ins count when explicitly published by the club."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:account-check"
    _attr_translation_key = "club_active_checkins"

    def __init__(
        self, coordinator: ClubCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "active_checkins")

    @property
    def native_value(self) -> int | None:
        snap = self.coordinator.data
        if not snap or not snap.occupancy.revealed:
            return None
        return snap.occupancy.active_checkins


class ClubTodayHoursSensor(_ScheduledHoursEntity):
    """Club opening hours for today in the club's local timezone."""

    _attr_icon = "mdi:clock-outline"
    _attr_translation_key = "club_today_hours"

    def __init__(
        self, coordinator: ClubCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "today_hours")

    @property
    def native_value(self) -> str | None:
        snap = self.coordinator.data
        if not snap:
            return None
        tz = parse_zone(snap.detail.zone_id)
        hours = build_club_hours(
            snap.detail.opening_hours, snap.detail.closing_periods
        )
        windows = hours.today_windows(datetime.now(tz).date())
        return ", ".join(windows) if windows else "closed"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        snap = self.coordinator.data
        if not snap:
            return {}
        tz = parse_zone(snap.detail.zone_id)
        hours = build_club_hours(
            snap.detail.opening_hours, snap.detail.closing_periods
        )
        info = hours.special_hours_info(datetime.now(tz).date())
        return {
            "special_hours_today": info["is_special"],
            "special_hours_reason": info["reason"],
            "typical_windows": info.get("typical_windows"),
        }


class ClubNextHoursChangeSensor(_ScheduledHoursEntity):
    """Timestamp of the next club open/close transition."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-fast"
    _attr_translation_key = "club_next_hours_change"

    def __init__(
        self, coordinator: ClubCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "next_hours_change")

    @property
    def native_value(self) -> datetime | None:
        snap = self.coordinator.data
        if not snap:
            return None
        tz = parse_zone(snap.detail.zone_id)
        hours = build_club_hours(
            snap.detail.opening_hours, snap.detail.closing_periods
        )
        return hours.next_change(datetime.now(tz))


class MembershipPlanSensor(PlanetFitnessEntity, SensorEntity):
    """Optional non-sensitive membership summary (disabled by default)."""

    _attr_entity_registry_enabled_default = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:card-account-details-outline"
    _attr_translation_key = "membership_plan"

    def __init__(
        self, coordinator: ClubCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "membership_plan")

    @property
    def native_value(self) -> str | None:
        snap = self.coordinator.data
        if not snap or not snap.membership:
            return None
        return snap.membership.plan_name

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        snap = self.coordinator.data
        if not snap or not snap.membership:
            return {}
        return {
            "renewal_date": (
                snap.membership.renewal_date.isoformat()
                if snap.membership.renewal_date
                else None
            ),
            "active": snap.membership.active,
        }


class ClubNextClassSensor(PlanetFitnessEntity, SensorEntity):
    """Start timestamp of the next upcoming group class at the club."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:dumbbell"
    _attr_translation_key = "club_next_class"

    def __init__(
        self, coordinator: CoursesCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "next_class")

    def _next_session(self):
        sessions = self.coordinator.data or []
        now = datetime.now(parse_zone(self.coordinator.zone_id))
        for session in sessions:
            if not session.canceled and session.end > now:
                return session
        return None

    @property
    def native_value(self) -> datetime | None:
        session = self._next_session()
        return session.start if session else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        session = self._next_session()
        if not session:
            return {"upcoming_classes_count": 0}
        now = datetime.now(parse_zone(self.coordinator.zone_id))
        upcoming = [
            s for s in (self.coordinator.data or []) if not s.canceled and s.end > now
        ]
        return {
            "class_name": session.name,
            "course_id": session.course_id,
            "end": session.end.isoformat(),
            "booked_participants": session.booked_participants,
            "max_participants": session.max_participants,
            "waiting_list_active": session.waiting_list_active,
            "pricing": session.pricing.as_dict(),
            "upcoming_classes_count": len(upcoming),
        }


class MemberNextBookingSensor(PlanetFitnessEntity, SensorEntity):
    """Start timestamp of the member's next upcoming booking."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:calendar-star"
    _attr_translation_key = "member_next_booking"

    def __init__(
        self, coordinator: BookingsCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "next_booking")

    def _next_booking(self):
        bookings = self.coordinator.data or []
        now = datetime.now(parse_zone(self.coordinator.zone_id))
        for booking in bookings:
            if (
                booking.end > now
                and booking.booking_status != BookingStatus.CANCELED
            ):
                return booking
        return None

    @property
    def native_value(self) -> datetime | None:
        booking = self._next_booking()
        return booking.start if booking else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        booking = self._next_booking()
        if not booking:
            return {}
        return {
            "title": booking.title,
            "item_type": booking.item_type,
            "end": booking.end.isoformat(),
            "status": booking.status,
            "normalized_status": booking.booking_status.value,
            "club_name": booking.studio_name,
        }


class MemberBookingsCountSensor(PlanetFitnessEntity, SensorEntity):
    """Count of the member's upcoming bookings."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:calendar-multiple-check"
    _attr_translation_key = "member_bookings_count"

    def __init__(
        self, coordinator: BookingsCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "bookings_count")

    @property
    def native_value(self) -> int:
        bookings = self.coordinator.data or []
        now = datetime.now(parse_zone(self.coordinator.zone_id))
        return sum(
            1
            for b in bookings
            if b.end > now and b.booking_status != BookingStatus.CANCELED
        )


class _AttendanceSensor(PlanetFitnessEntity, SensorEntity):
    """Optional privacy-sensitive attendance sensor (disabled by default)."""

    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: AttendanceCoordinator,
        entry: PlanetFitnessConfigEntry,
        suffix: str,
    ) -> None:
        super().__init__(coordinator, entry, f"attendance_{suffix}")


class AttendanceVisitsWeekSensor(_AttendanceSensor):
    """Number of gym check-ins in the current ISO week."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:calendar-week"
    _attr_translation_key = "attendance_visits_week"

    def __init__(
        self, coordinator: AttendanceCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "visits_week")

    @property
    def native_value(self) -> int | None:
        return (
            self.coordinator.data.visits_this_week if self.coordinator.data else None
        )


class AttendanceVisits30dSensor(_AttendanceSensor):
    """Number of gym check-ins in the last 30 days."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:calendar-month"
    _attr_translation_key = "attendance_visits_30d"

    def __init__(
        self, coordinator: AttendanceCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "visits_30d")

    @property
    def native_value(self) -> int | None:
        return self.coordinator.data.visits_30_days if self.coordinator.data else None


class AttendanceVisitsYearSensor(_AttendanceSensor):
    """Number of gym check-ins in the current calendar year."""

    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_icon = "mdi:counter"
    _attr_translation_key = "attendance_visits_year"

    def __init__(
        self, coordinator: AttendanceCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "visits_year")

    @property
    def native_value(self) -> int | None:
        return self.coordinator.data.visits_year if self.coordinator.data else None


class AttendanceWeeklyStreakSensor(_AttendanceSensor):
    """Consecutive ISO weeks with at least one gym check-in."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:fire"
    _attr_translation_key = "attendance_weekly_streak"

    def __init__(
        self, coordinator: AttendanceCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "weekly_streak")

    @property
    def native_value(self) -> int | None:
        return (
            self.coordinator.data.current_week_streak if self.coordinator.data else None
        )


class AttendanceLastVisitSensor(_AttendanceSensor):
    """Date of the most recent recorded gym check-in."""

    _attr_device_class = SensorDeviceClass.DATE
    _attr_icon = "mdi:calendar-check-outline"
    _attr_translation_key = "attendance_last_visit"

    def __init__(
        self, coordinator: AttendanceCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "last_visit")

    @property
    def native_value(self) -> date | None:
        return self.coordinator.data.last_visit_date if self.coordinator.data else None


class AttendanceDaysSinceVisitSensor(_AttendanceSensor):
    """Number of days elapsed since the most recent recorded gym check-in."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "d"
    _attr_icon = "mdi:history"
    _attr_translation_key = "attendance_days_since_visit"

    def __init__(
        self, coordinator: AttendanceCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "days_since_visit")

    @property
    def native_value(self) -> int | None:
        return (
            self.coordinator.data.days_since_last_visit
            if self.coordinator.data
            else None
        )
