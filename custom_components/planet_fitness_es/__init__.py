"""Planet Fitness España integration for Home Assistant."""

from __future__ import annotations

import logging

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailed

from .api import PlanetFitnessClient
from .const import (
    ALL_WEEKDAYS,
    CONF_CUTS_TIME_FROM,
    CONF_CUTS_TIME_TO,
    CONF_CUTS_WEEKDAYS,
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONFIG_VERSION,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DOMAIN,
)
from .coordinator import (
    AttendanceCoordinator,
    BookingsCoordinator,
    ClubCoordinator,
    CoursesCoordinator,
    CutsCoordinator,
    PlanetFitnessConfigEntry,
    PlanetFitnessRuntimeData,
    is_attendance_enabled,
    is_member_entry,
)
from .services import async_register_services, async_unregister_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.CALENDAR,
]


async def async_migrate_entry(
    hass: HomeAssistant, entry: PlanetFitnessConfigEntry
) -> bool:
    """Migrate config entries safely while preserving credentials and identifiers."""
    if entry.version > CONFIG_VERSION:
        _LOGGER.error(
            "Cannot downgrade Planet Fitness España entry from v%s to v%s",
            entry.version,
            CONFIG_VERSION,
        )
        return False
    if entry.version < 2:
        new_options = dict(entry.options)
        new_options.setdefault(CONF_CUTS_WEEKDAYS, list(ALL_WEEKDAYS))
        new_options.setdefault(CONF_CUTS_TIME_FROM, DEFAULT_CUTS_TIME_FROM)
        new_options.setdefault(CONF_CUTS_TIME_TO, DEFAULT_CUTS_TIME_TO)
        hass.config_entries.async_update_entry(
            entry, options=new_options, version=2
        )
        _LOGGER.info("Migrated Planet Fitness España config entry to v2")
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: PlanetFitnessConfigEntry
) -> bool:
    """Set up Planet Fitness España from a config entry."""
    member_mode = is_member_entry(entry)
    client = PlanetFitnessClient(
        async_get_clientsession(hass),
        email=entry.data.get(CONF_EMAIL) if member_mode else None,
        password=entry.data.get(CONF_PASSWORD) if member_mode else None,
    )

    club = ClubCoordinator(hass, entry, client)
    cuts = CutsCoordinator(hass, entry, client, club)
    courses = CoursesCoordinator(hass, entry, client)
    bookings = BookingsCoordinator(hass, entry, client) if member_mode else None
    attendance = (
        AttendanceCoordinator(hass, entry, client)
        if is_attendance_enabled(entry)
        else None
    )

    # First refresh of club details validates connectivity (and auth in member mode)
    await club.async_config_entry_first_refresh()

    # Isolate secondary datasets so a failure in PF Cuts, classes, bookings,
    # or attendance never prevents the rest of the integration from loading.
    for secondary in (cuts, courses, bookings, attendance):
        if secondary is None:
            continue
        try:
            await secondary.async_refresh()
            if isinstance(secondary.last_exception, ConfigEntryAuthFailed):
                raise secondary.last_exception
        except ConfigEntryAuthFailed:
            raise
        except (UpdateFailed, ConfigEntryNotReady) as err:
            _LOGGER.warning(
                "Initial refresh for %s deferred due to error: %s",
                secondary.name,
                err,
            )

    entry.runtime_data = PlanetFitnessRuntimeData(
        client=client,
        club=club,
        cuts=cuts,
        courses=courses,
        bookings=bookings,
        attendance=attendance,
        studio_id=int(entry.data[CONF_STUDIO_ID]),
        studio_name=str(
            club.data.detail.name
            if club.data
            else entry.data.get(CONF_STUDIO_NAME, f"Club {entry.data[CONF_STUDIO_ID]}")
        ),
        is_member_mode=member_mode,
    )

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await async_register_services(hass)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: PlanetFitnessConfigEntry
) -> bool:
    """Unload a Planet Fitness España config entry cleanly."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        remaining = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id and hasattr(e, "runtime_data") and e.runtime_data is not None
        ]
        if not remaining:
            await async_unregister_services(hass)
    return unload_ok


async def _async_reload_entry(
    hass: HomeAssistant, entry: PlanetFitnessConfigEntry
) -> None:
    """Reload entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
