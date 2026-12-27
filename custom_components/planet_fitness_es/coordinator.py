"""Independent DataUpdateCoordinators and smart persisted slot deduplication."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    PlanetFitnessAuthError,
    PlanetFitnessClient,
    PlanetFitnessError,
    PlanetFitnessPermissionError,
    PlanetFitnessRateLimitError,
)
from .const import (
    ALERT_MODE_ANY,
    ALERT_MODE_BEFORE_NEXT_BOOKING,
    ALERT_MODE_BEST_ONLY,
    ALERT_MODE_NEXT_DAYS,
    ALERT_MODES,
    ALL_WEEKDAYS,
    AUTH_MODE_MEMBER,
    CONF_ALERT_COOLDOWN_MINUTES,
    CONF_ALERT_GROUP_SLOTS,
    CONF_ALERT_MAX_DAYS,
    CONF_ALERT_MODE,
    CONF_ALLOW_BOOKING_WRITES,
    CONF_AUTH_MODE,
    CONF_BENEFIT_IDS,
    CONF_BOOKINGS_SCAN_INTERVAL,
    CONF_CLUB_SCAN_INTERVAL,
    CONF_COURSES_SCAN_INTERVAL,
    CONF_CUTS_SCAN_INTERVAL,
    CONF_CUTS_TIME_FROM,
    CONF_CUTS_TIME_TO,
    CONF_CUTS_WEEKDAYS,
    CONF_ENABLE_ATTENDANCE,
    CONF_HORIZON_DAYS,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    DEFAULT_ALERT_COOLDOWN_MINUTES,
    DEFAULT_ALERT_GROUP_SLOTS,
    DEFAULT_ALERT_MAX_DAYS,
    DEFAULT_ALERT_MODE,
    DEFAULT_ATTENDANCE_SCAN_INTERVAL,
    DEFAULT_BOOKINGS_SCAN_INTERVAL,
    DEFAULT_CLUB_SCAN_INTERVAL,
    DEFAULT_COURSES_SCAN_INTERVAL,
    DEFAULT_CUTS_SCAN_INTERVAL,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DEFAULT_HORIZON_DAYS,
    DEFAULT_TIMEZONE,
    DOMAIN,
    EVENT_SLOT_AVAILABLE,
    STATIC_CACHE_TTL_HOURS,
)
from .hours import build_club_hours
from .models import (
    AppointmentSlot,
    AttendanceSummary,
    BenefitAvailability,
    BookingStatus,
    ClubSnapshot,
    CourseSession,
    MemberBooking,
    MembershipSummary,
    SlotAvailabilityStatus,
    SlotFilter,
    parse_zone,
)
from .trend import (
    OccupancySample,
    OccupancyTrend,
    TrendResult,
    measure_occupancy_trend,
    prune_samples,
)

_LOGGER = logging.getLogger(__name__)
_SLOT_STORE_VERSION = 1
_MAX_UNGROUPED_EVENTS_PER_POLL = 10

type PlanetFitnessConfigEntry = ConfigEntry[PlanetFitnessRuntimeData]


class _BasePFCoordinator[T](DataUpdateCoordinator[T]):
    """Shared error mapping and last-successful-update tracking."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
        name: str,
        interval_minutes: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{name}",
            update_interval=timedelta(minutes=interval_minutes),
        )
        self.client = client
        self.last_successful_update: datetime | None = None
        self.last_error_code: str | None = None
        self._rate_limit_until: datetime | None = None

    async def _async_update_data(self) -> T:
        now = datetime.now(UTC)
        if self._rate_limit_until is not None and now < self._rate_limit_until:
            remaining = int((self._rate_limit_until - now).total_seconds())
            raise UpdateFailed(f"Rate limit cooldown active ({remaining}s remaining)")
        try:
            data = await self._fetch()
        except PlanetFitnessAuthError as err:
            self.last_error_code = "auth_failed"
            raise ConfigEntryAuthFailed(str(err)) from err
        except PlanetFitnessPermissionError as err:
            self.last_error_code = "forbidden"
            raise UpdateFailed(f"Permission denied: {err}") from err
        except PlanetFitnessRateLimitError as err:
            self.last_error_code = "rate_limited"
            if err.retry_after:
                self._rate_limit_until = now + timedelta(seconds=err.retry_after)
            raise UpdateFailed(str(err)) from err
        except PlanetFitnessError as err:
            self.last_error_code = "api_error"
            raise UpdateFailed(str(err)) from err

        self.last_successful_update = datetime.now(UTC)
        self.last_error_code = None
        self._rate_limit_until = None
        return data

    async def _fetch(self) -> T:
        raise NotImplementedError


class ClubCoordinator(_BasePFCoordinator[ClubSnapshot]):
    """Coordinator for studio details, opening hours, occupancy, and membership."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
    ) -> None:
        interval = int(
            entry.options.get(CONF_CLUB_SCAN_INTERVAL, DEFAULT_CLUB_SCAN_INTERVAL)
        )
        super().__init__(hass, entry, client, "club", interval)
        self.studio_id = int(entry.data[CONF_STUDIO_ID])
        self._occupancy_samples: list[OccupancySample] = []
        self.occupancy_trend: TrendResult | None = None
        self._cached_membership: MembershipSummary | None = None
        self._membership_fetched_at: datetime | None = None

    async def _fetch(self) -> ClubSnapshot:
        detail = await self.client.async_get_studio_detail(self.studio_id)
        hours = build_club_hours(detail.opening_hours, detail.closing_periods)
        now_local = datetime.now(parse_zone(detail.zone_id))
        club_open = hours.is_open_at(now_local) if detail.opening_hours else None

        occupancy = await self.client.async_get_occupancy(
            self.studio_id, zone_id=detail.zone_id, club_open=club_open
        )
        if (
            occupancy.revealed
            and occupancy.current_percentage is not None
            and club_open is not False
        ):
            now_mono = time.monotonic()
            self._occupancy_samples.append(
                OccupancySample(at=now_mono, percentage=occupancy.current_percentage)
            )
            self._occupancy_samples = prune_samples(
                self._occupancy_samples, now_mono
            )
            prev = (
                self.occupancy_trend.direction
                if self.occupancy_trend is not None
                else OccupancyTrend.STEADY
            )
            self.occupancy_trend = measure_occupancy_trend(
                self._occupancy_samples, previous=prev
            )
        else:
            self.occupancy_trend = None

        membership = self._cached_membership
        now_utc = datetime.now(UTC)
        if self.client.is_member_mode and (
            self._membership_fetched_at is None
            or now_utc - self._membership_fetched_at
            >= timedelta(hours=STATIC_CACHE_TTL_HOURS)
        ):
            try:
                membership = await self.client.async_get_membership_summary()
            except PlanetFitnessError as err:
                _LOGGER.debug("Optional membership summary skipped: %s", err)
            else:
                self._cached_membership = membership
                self._membership_fetched_at = now_utc

        return ClubSnapshot(
            detail=detail,
            occupancy=occupancy,
            checked_at=now_utc,
            membership=membership,
        )


class CutsCoordinator(_BasePFCoordinator[dict[int, BenefitAvailability]]):
    """Coordinator for PF Cuts availability with smart anti-spam alert engine."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
        club_coordinator: ClubCoordinator,
        bookings_coordinator: BookingsCoordinator | None = None,
    ) -> None:
        interval = int(
            entry.options.get(CONF_CUTS_SCAN_INTERVAL, DEFAULT_CUTS_SCAN_INTERVAL)
        )
        super().__init__(hass, entry, client, "cuts", interval)
        self.studio_id = int(entry.data[CONF_STUDIO_ID])
        self.studio_name = str(entry.data.get(CONF_STUDIO_NAME, f"Club {self.studio_id}"))
        self.zone_id = str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE))
        self.benefit_ids: list[int] = [
            int(b) for b in entry.data.get(CONF_BENEFIT_IDS, [])
        ]
        self.horizon_days = int(
            entry.options.get(CONF_HORIZON_DAYS, DEFAULT_HORIZON_DAYS)
        )
        raw_days = entry.options.get(CONF_CUTS_WEEKDAYS, list(ALL_WEEKDAYS))
        valid_days = tuple(d for d in raw_days if d in ALL_WEEKDAYS) or ALL_WEEKDAYS
        self.slot_filter = SlotFilter(
            weekdays=valid_days,
            time_from=str(
                entry.options.get(CONF_CUTS_TIME_FROM, DEFAULT_CUTS_TIME_FROM)
            ),
            time_to=str(entry.options.get(CONF_CUTS_TIME_TO, DEFAULT_CUTS_TIME_TO)),
        )
        raw_mode = str(entry.options.get(CONF_ALERT_MODE, DEFAULT_ALERT_MODE))
        self.alert_mode: str = (
            raw_mode if raw_mode in ALERT_MODES else DEFAULT_ALERT_MODE
        )
        self.alert_cooldown_minutes: int = max(
            0,
            int(
                entry.options.get(
                    CONF_ALERT_COOLDOWN_MINUTES, DEFAULT_ALERT_COOLDOWN_MINUTES
                )
            ),
        )
        self.alert_max_days: int = max(
            1,
            min(
                28,
                int(entry.options.get(CONF_ALERT_MAX_DAYS, DEFAULT_ALERT_MAX_DAYS)),
            ),
        )
        self.alert_group_slots: bool = bool(
            entry.options.get(CONF_ALERT_GROUP_SLOTS, DEFAULT_ALERT_GROUP_SLOTS)
        )

        self._club_coordinator = club_coordinator
        self._bookings_coordinator = bookings_coordinator
        self._store: Store[dict[str, Any]] = Store(
            hass, _SLOT_STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.cuts_slots"
        )
        self._store_loaded = False
        self._initialized = False
        self._active_slot_keys: set[str] = set()
        self._stored_filter_signature: str | None = None
        self._known_dates: dict[str, set[str]] = {}
        self._last_alert_at: dict[str, datetime] = {}
        self._benefit_names: dict[int, str] = {}

    @property
    def _current_alert_signature(self) -> str:
        return (
            f"{self.slot_filter.signature}|{self.alert_mode}|"
            f"{self.alert_max_days}"
        )

    async def async_load_state(self) -> None:
        """Restore persisted slot keys, dates, filter signature, and cooldowns."""
        if self._store_loaded:
            return
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            self._initialized = bool(stored.get("initialized", False))
            keys = stored.get("active_keys")
            if isinstance(keys, list):
                self._active_slot_keys = {str(k) for k in keys}
            sig = stored.get("filter_signature")
            if isinstance(sig, str):
                self._stored_filter_signature = sig
            raw_dates = stored.get("known_dates")
            if isinstance(raw_dates, dict):
                self._known_dates = {
                    str(bid): {str(d) for d in vals}
                    for bid, vals in raw_dates.items()
                    if isinstance(vals, list)
                }
            raw_alerts = stored.get("last_alert_at")
            if isinstance(raw_alerts, dict):
                for bid, iso in raw_alerts.items():
                    if isinstance(iso, str):
                        try:
                            self._last_alert_at[str(bid)] = datetime.fromisoformat(iso)
                        except ValueError:
                            continue
        self._store_loaded = True

    async def async_remove_storage(self) -> None:
        """Remove persisted slot store when the config entry is deleted."""
        await self._store.async_remove()

    def _member_booked_windows(self) -> list[MemberBooking]:
        if self._bookings_coordinator is None:
            return []
        return [
            b
            for b in (self._bookings_coordinator.data or [])
            if b.booking_status != BookingStatus.CANCELED
        ]

    def _is_already_booked_by_member(
        self, slot: AppointmentSlot, bookings: list[MemberBooking]
    ) -> bool:
        for booking in bookings:
            if booking.start != slot.start or booking.end != slot.end:
                continue
            if booking.studio_id is not None and booking.studio_id != slot.studio_id:
                continue
            if booking.benefit_id is not None and booking.benefit_id != slot.benefit_id:
                continue
            return True
        return False

    def _next_member_booking_start(
        self, benefit_id: int, bookings: list[MemberBooking], now_local: datetime
    ) -> datetime | None:
        future_exact = [
            b.start
            for b in bookings
            if b.start > now_local and b.benefit_id == benefit_id
        ]
        if future_exact:
            return min(future_exact)
        future_appt = [
            b.start
            for b in bookings
            if b.start > now_local and b.item_type.upper() != "COURSE"
        ]
        return min(future_appt) if future_appt else None

    def _select_alert_candidates(
        self,
        raw_avail: BenefitAvailability,
        filtered_avail: BenefitAvailability,
        *,
        now_local: datetime,
        bookings: list[MemberBooking],
    ) -> list[AppointmentSlot]:
        pool = (
            raw_avail.slots
            if self.alert_mode == ALERT_MODE_ANY
            else filtered_avail.slots
        )
        # Never alert on past slots or slots already booked by the member
        eligible = [
            s
            for s in pool
            if s.start > now_local
            and not s.already_booked
            and not self._is_already_booked_by_member(s, bookings)
        ]

        if self.alert_mode == ALERT_MODE_NEXT_DAYS:
            cutoff_day = now_local.date() + timedelta(days=self.alert_max_days - 1)
            eligible = [s for s in eligible if s.start.date() <= cutoff_day]
        elif self.alert_mode == ALERT_MODE_BEFORE_NEXT_BOOKING:
            next_bk = self._next_member_booking_start(
                raw_avail.benefit_id, bookings, now_local
            )
            if next_bk is not None:
                eligible = [s for s in eligible if s.start < next_bk]

        return eligible

    @staticmethod
    def _classify_trigger_reason(
        new_slots: list[AppointmentSlot], prev_dates: set[str]
    ) -> str:
        if not prev_dates:
            return "new_slot"
        max_prev = max(prev_dates)
        new_dates = {s.start.date().isoformat() for s in new_slots}
        if any(d > max_prev for d in new_dates):
            return "new_days_published"
        return "released_slot"

    async def _fetch(self) -> dict[int, BenefitAvailability]:
        await self.async_load_state()
        recovering_from_error = self.last_error_code is not None
        benefit_ids = list(self.benefit_ids)
        if not benefit_ids:
            discovered = await self.client.async_get_benefits(self.studio_id)
            benefit_ids = [b.benefit_id for b in discovered]
            self._benefit_names = {b.benefit_id: b.name for b in discovered}

        studio_detail = (
            self._club_coordinator.data.detail if self._club_coordinator.data else None
        )
        zone_id = studio_detail.zone_id if studio_detail else self.zone_id
        now_local = datetime.now(parse_zone(zone_id))
        now_utc = datetime.now(UTC)
        bookings = self._member_booked_windows()

        current_sig = self._current_alert_signature
        filter_changed = (
            self._initialized
            and self._stored_filter_signature is not None
            and self._stored_filter_signature != current_sig
        )
        suppress_alerts = (
            (not self._initialized) or filter_changed or recovering_from_error
        )

        results: dict[int, BenefitAvailability] = {}
        current_keys: set[str] = set()
        new_known_dates: dict[str, set[str]] = {}
        new_events: list[dict[str, Any]] = []

        for benefit_id in benefit_ids:
            raw_avail = await self.client.async_get_benefit_availability(
                self.studio_id,
                benefit_id,
                horizon_days=self.horizon_days,
                studio_detail=studio_detail,
                benefit_name=self._benefit_names.get(benefit_id),
            )
            self._benefit_names[benefit_id] = raw_avail.benefit_name
            avail = _apply_slot_filter(raw_avail, self.slot_filter)
            results[benefit_id] = avail

            bid_key = str(benefit_id)
            prev_dates = self._known_dates.get(bid_key, set())
            new_known_dates[bid_key] = {
                s.start.date().isoformat() for s in raw_avail.slots
            }

            candidates = self._select_alert_candidates(
                raw_avail, avail, now_local=now_local, bookings=bookings
            )
            new_slots: list[AppointmentSlot] = []
            for slot in candidates:
                key = slot.stable_key
                current_keys.add(key)
                if not suppress_alerts and key not in self._active_slot_keys:
                    new_slots.append(slot)

            if not new_slots:
                continue

            if self.alert_mode == ALERT_MODE_BEST_ONLY:
                new_slots = [new_slots[0]]

            # Cooldown gate per benefit
            if self.alert_cooldown_minutes > 0:
                last_at = self._last_alert_at.get(bid_key)
                if last_at is not None and (
                    now_utc - last_at < timedelta(minutes=self.alert_cooldown_minutes)
                ):
                    continue

            trigger_reason = self._classify_trigger_reason(new_slots, prev_dates)
            self._last_alert_at[bid_key] = now_utc

            if self.alert_group_slots:
                first = new_slots[0]
                new_events.append(
                    {
                        "entry_id": (
                            self.config_entry.entry_id if self.config_entry else None
                        ),
                        "club_name": self.studio_name,
                        "benefit_id": avail.benefit_id,
                        "service_name": avail.benefit_name,
                        "slot_key": first.stable_key,
                        "start": first.start.isoformat(),
                        "end": first.end.isoformat(),
                        "booking_url": avail.booking_url,
                        "slots_count": len(new_slots),
                        "grouped": len(new_slots) > 1,
                        "trigger_reason": trigger_reason,
                        "alert_mode": self.alert_mode,
                        "slots": [
                            {
                                "slot_key": s.stable_key,
                                "start": s.start.isoformat(),
                                "end": s.end.isoformat(),
                            }
                            for s in new_slots[:10]
                        ],
                    }
                )
            else:
                new_events.extend(
                    {
                        "entry_id": (
                            self.config_entry.entry_id
                            if self.config_entry
                            else None
                        ),
                        "club_name": self.studio_name,
                        "benefit_id": avail.benefit_id,
                        "service_name": avail.benefit_name,
                        "slot_key": slot.stable_key,
                        "start": slot.start.isoformat(),
                        "end": slot.end.isoformat(),
                        "booking_url": avail.booking_url,
                        "slots_count": 1,
                        "grouped": False,
                        "trigger_reason": trigger_reason,
                        "alert_mode": self.alert_mode,
                    }
                    for slot in new_slots[:_MAX_UNGROUPED_EVENTS_PER_POLL]
                )

        # Persist only after a complete successful poll so transient errors never clear state
        changed = (
            (not self._initialized)
            or (current_keys != self._active_slot_keys)
            or (self._stored_filter_signature != current_sig)
            or (new_known_dates != self._known_dates)
            or bool(new_events)
        )
        self._active_slot_keys = current_keys
        self._stored_filter_signature = current_sig
        self._known_dates = new_known_dates
        self._initialized = True
        if changed:
            await self._store.async_save(
                {
                    "initialized": True,
                    "active_keys": sorted(self._active_slot_keys),
                    "filter_signature": self._stored_filter_signature,
                    "known_dates": {
                        k: sorted(v) for k, v in self._known_dates.items()
                    },
                    "last_alert_at": {
                        k: v.isoformat() for k, v in self._last_alert_at.items()
                    },
                }
            )

        for payload in new_events:
            self.hass.bus.async_fire(EVENT_SLOT_AVAILABLE, payload)

        return results


class CoursesCoordinator(_BasePFCoordinator[list[CourseSession]]):
    """Coordinator for scheduled club classes/courses."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
    ) -> None:
        interval = int(
            entry.options.get(CONF_COURSES_SCAN_INTERVAL, DEFAULT_COURSES_SCAN_INTERVAL)
        )
        super().__init__(hass, entry, client, "courses", interval)
        self.studio_id = int(entry.data[CONF_STUDIO_ID])
        self.zone_id = str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE))

    async def _fetch(self) -> list[CourseSession]:
        return await self.client.async_get_courses(
            self.studio_id, days=14, zone_id=self.zone_id
        )


class BookingsCoordinator(_BasePFCoordinator[list[MemberBooking]]):
    """Coordinator for authenticated member's upcoming bookings (Mis reservas)."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
    ) -> None:
        interval = int(
            entry.options.get(
                CONF_BOOKINGS_SCAN_INTERVAL, DEFAULT_BOOKINGS_SCAN_INTERVAL
            )
        )
        super().__init__(hass, entry, client, "bookings", interval)
        self.zone_id = str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE))

    async def _fetch(self) -> list[MemberBooking]:
        return await self.client.async_get_bookings(zone_id=self.zone_id)


class AttendanceCoordinator(_BasePFCoordinator[AttendanceSummary]):
    """Coordinator for optional member attendance statistics."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
    ) -> None:
        super().__init__(
            hass, entry, client, "attendance", DEFAULT_ATTENDANCE_SCAN_INTERVAL
        )
        self.zone_id = str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE))

    async def _fetch(self) -> AttendanceSummary:
        return await self.client.async_get_attendance_summary(zone_id=self.zone_id)


@dataclass
class PlanetFitnessRuntimeData:
    """Typed runtime container stored on ConfigEntry.runtime_data."""

    client: PlanetFitnessClient
    club: ClubCoordinator
    cuts: CutsCoordinator
    courses: CoursesCoordinator
    bookings: BookingsCoordinator | None
    attendance: AttendanceCoordinator | None
    studio_id: int
    studio_name: str
    is_member_mode: bool

    @property
    def allow_booking_writes(self) -> bool:
        return bool(
            self.is_member_mode
            and self.club.config_entry is not None
            and self.club.config_entry.options.get(CONF_ALLOW_BOOKING_WRITES, False)
        )


def _apply_slot_filter(
    avail: BenefitAvailability, slot_filter: SlotFilter
) -> BenefitAvailability:
    """Filter PF Cuts slots by weekday and local time window without losing raw count."""
    total_raw = len(avail.slots)
    if not slot_filter.is_active:
        return replace(
            avail,
            total_unfiltered_slots=total_raw,
            active_filter=slot_filter.as_dict(),
        )
    filtered = tuple(s for s in avail.slots if slot_filter.matches(s))
    status = avail.status
    if filtered:
        status = SlotAvailabilityStatus.AVAILABLE
    elif status == SlotAvailabilityStatus.AVAILABLE:
        status = SlotAvailabilityStatus.NO_SLOTS
    return replace(
        avail,
        status=status,
        slots=filtered,
        next_available_slot=filtered[0] if filtered else None,
        total_unfiltered_slots=total_raw,
        active_filter=slot_filter.as_dict(),
    )


def is_member_entry(entry: ConfigEntry) -> bool:
    return entry.data.get(CONF_AUTH_MODE) == AUTH_MODE_MEMBER


def is_attendance_enabled(entry: ConfigEntry) -> bool:
    return is_member_entry(entry) and bool(
        entry.options.get(CONF_ENABLE_ATTENDANCE, False)
    )
