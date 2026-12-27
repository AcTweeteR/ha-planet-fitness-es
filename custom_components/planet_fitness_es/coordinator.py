"""Independent DataUpdateCoordinators and persisted slot deduplication."""

from __future__ import annotations

import logging
from dataclasses import dataclass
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
    AUTH_MODE_MEMBER,
    CONF_AUTH_MODE,
    CONF_BENEFIT_IDS,
    CONF_BOOKINGS_SCAN_INTERVAL,
    CONF_CLUB_SCAN_INTERVAL,
    CONF_COURSES_SCAN_INTERVAL,
    CONF_CUTS_SCAN_INTERVAL,
    CONF_ENABLE_ATTENDANCE,
    CONF_HORIZON_DAYS,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    DEFAULT_ATTENDANCE_SCAN_INTERVAL,
    DEFAULT_BOOKINGS_SCAN_INTERVAL,
    DEFAULT_CLUB_SCAN_INTERVAL,
    DEFAULT_COURSES_SCAN_INTERVAL,
    DEFAULT_CUTS_SCAN_INTERVAL,
    DEFAULT_HORIZON_DAYS,
    DEFAULT_TIMEZONE,
    DOMAIN,
    EVENT_SLOT_AVAILABLE,
)
from .models import (
    AttendanceSummary,
    BenefitAvailability,
    ClubSnapshot,
    CourseSession,
    MemberBooking,
)

_LOGGER = logging.getLogger(__name__)
_SLOT_STORE_VERSION = 1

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
    """Coordinator for studio details, opening hours, and club occupancy."""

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

    async def _fetch(self) -> ClubSnapshot:
        detail = await self.client.async_get_studio_detail(self.studio_id)
        occupancy = await self.client.async_get_occupancy(
            self.studio_id, zone_id=detail.zone_id
        )
        return ClubSnapshot(
            detail=detail,
            occupancy=occupancy,
            checked_at=datetime.now(UTC),
        )


class CutsCoordinator(_BasePFCoordinator[dict[int, BenefitAvailability]]):
    """Coordinator for PF Cuts availability with persisted alert deduplication."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
        club_coordinator: ClubCoordinator,
    ) -> None:
        interval = int(
            entry.options.get(CONF_CUTS_SCAN_INTERVAL, DEFAULT_CUTS_SCAN_INTERVAL)
        )
        super().__init__(hass, entry, client, "cuts", interval)
        self.studio_id = int(entry.data[CONF_STUDIO_ID])
        self.studio_name = str(entry.data.get(CONF_STUDIO_NAME, f"Club {self.studio_id}"))
        self.benefit_ids: list[int] = [
            int(b) for b in entry.data.get(CONF_BENEFIT_IDS, [])
        ]
        self.horizon_days = int(
            entry.options.get(CONF_HORIZON_DAYS, DEFAULT_HORIZON_DAYS)
        )
        self._club_coordinator = club_coordinator
        self._store: Store[dict[str, Any]] = Store(
            hass, _SLOT_STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.cuts_slots"
        )
        self._store_loaded = False
        self._initialized = False
        self._active_slot_keys: set[str] = set()
        self._benefit_names: dict[int, str] = {}

    async def async_load_state(self) -> None:
        """Restore persisted active slot keys so reloads/restarts never duplicate alerts."""
        if self._store_loaded:
            return
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            self._initialized = bool(stored.get("initialized", False))
            keys = stored.get("active_keys")
            if isinstance(keys, list):
                self._active_slot_keys = {str(k) for k in keys}
        self._store_loaded = True

    async def _fetch(self) -> dict[int, BenefitAvailability]:
        await self.async_load_state()
        benefit_ids = list(self.benefit_ids)
        if not benefit_ids:
            discovered = await self.client.async_get_benefits(self.studio_id)
            benefit_ids = [b.benefit_id for b in discovered]
            self._benefit_names = {b.benefit_id: b.name for b in discovered}

        studio_detail = (
            self._club_coordinator.data.detail if self._club_coordinator.data else None
        )
        results: dict[int, BenefitAvailability] = {}
        current_keys: set[str] = set()
        new_events: list[dict[str, Any]] = []

        for benefit_id in benefit_ids:
            avail = await self.client.async_get_benefit_availability(
                self.studio_id,
                benefit_id,
                horizon_days=self.horizon_days,
                studio_detail=studio_detail,
                benefit_name=self._benefit_names.get(benefit_id),
            )
            self._benefit_names[benefit_id] = avail.benefit_name
            results[benefit_id] = avail

            for slot in avail.slots:
                key = slot.stable_key
                current_keys.add(key)
                if self._initialized and key not in self._active_slot_keys:
                    new_events.append(
                        {
                            "entry_id": self.config_entry.entry_id
                            if self.config_entry
                            else None,
                            "club_name": self.studio_name,
                            "benefit_id": avail.benefit_id,
                            "service_name": avail.benefit_name,
                            "slot_key": key,
                            "start": slot.start.isoformat(),
                            "end": slot.end.isoformat(),
                            "booking_url": avail.booking_url,
                        }
                    )

        # Persist only after a complete successful poll so transient errors never clear state
        changed = (not self._initialized) or (current_keys != self._active_slot_keys)
        self._active_slot_keys = current_keys
        self._initialized = True
        if changed:
            await self._store.async_save(
                {
                    "initialized": True,
                    "active_keys": sorted(self._active_slot_keys),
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
            and self.club.config_entry.options.get("allow_booking_writes", False)
        )


def is_member_entry(entry: ConfigEntry) -> bool:
    return entry.data.get(CONF_AUTH_MODE) == AUTH_MODE_MEMBER


def is_attendance_enabled(entry: ConfigEntry) -> bool:
    return is_member_entry(entry) and bool(
        entry.options.get(CONF_ENABLE_ATTENDANCE, False)
    )
