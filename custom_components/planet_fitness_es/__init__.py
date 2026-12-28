"""Planet Fitness España integration for Home Assistant."""

from __future__ import annotations

import logging

import aiohttp
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import UpdateFailed

from .api import PlanetFitnessClient
from .confirmations import ConfirmationStore
from .const import (
    ALL_WEEKDAYS,
    CONF_ACCOUNT_HASH,
    CONF_ADAPTIVE_POLLING,
    CONF_ALERT_COOLDOWN_MINUTES,
    CONF_ALERT_GROUP_SLOTS,
    CONF_ALERT_MAX_DAYS,
    CONF_ALERT_MODE,
    CONF_ALLOW_AUTO_BOOKING,
    CONF_ALLOW_BOOKING_WRITES,
    CONF_ALLOW_CONTINGENT_BOOKING,
    CONF_CUTS_TIME_FROM,
    CONF_CUTS_TIME_TO,
    CONF_CUTS_WEEKDAYS,
    CONF_EMAIL,
    CONF_ENABLE_ALERTS,
    CONF_PASSWORD,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    CONFIG_VERSION,
    DEFAULT_ALERT_COOLDOWN_MINUTES,
    DEFAULT_ALERT_GROUP_SLOTS,
    DEFAULT_ALERT_MAX_DAYS,
    DEFAULT_ALERT_MODE,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DEFAULT_TIMEZONE,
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
from .services import (
    async_register_services,
    async_unregister_services,
    release_write_lock,
)
from .watches import WatchManager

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

    new_options = dict(entry.options)
    if entry.version < 2:
        new_options.setdefault(CONF_CUTS_WEEKDAYS, list(ALL_WEEKDAYS))
        new_options.setdefault(CONF_CUTS_TIME_FROM, DEFAULT_CUTS_TIME_FROM)
        new_options.setdefault(CONF_CUTS_TIME_TO, DEFAULT_CUTS_TIME_TO)
        hass.config_entries.async_update_entry(entry, options=new_options, version=2)
        _LOGGER.info("Migrated Planet Fitness España config entry to v2")

    if entry.version < 3:
        new_options.setdefault(CONF_ALERT_MODE, DEFAULT_ALERT_MODE)
        new_options.setdefault(
            CONF_ALERT_COOLDOWN_MINUTES, DEFAULT_ALERT_COOLDOWN_MINUTES
        )
        new_options.setdefault(CONF_ALERT_MAX_DAYS, DEFAULT_ALERT_MAX_DAYS)
        new_options.setdefault(CONF_ALERT_GROUP_SLOTS, DEFAULT_ALERT_GROUP_SLOTS)
        hass.config_entries.async_update_entry(entry, options=new_options, version=3)
        _LOGGER.info("Migrated Planet Fitness España config entry to v3")

    if entry.version < 4:
        # Preserve existing allow_booking_writes untouched; default new write gates to False
        new_options.setdefault(CONF_ALLOW_AUTO_BOOKING, False)
        new_options.setdefault(CONF_ALLOW_CONTINGENT_BOOKING, False)
        new_options.setdefault(CONF_ADAPTIVE_POLLING, True)
        new_options.setdefault(CONF_ENABLE_ALERTS, True)
        hass.config_entries.async_update_entry(entry, options=new_options, version=4)
        _LOGGER.info("Migrated Planet Fitness España config entry to v4")

    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: PlanetFitnessConfigEntry
) -> bool:
    """Set up Planet Fitness España from a config entry with isolated cookies."""
    member_mode = is_member_entry(entry)
    if (
        member_mode
        and not entry.options.get(CONF_ALLOW_BOOKING_WRITES, False)
        and entry.options.get(CONF_ALLOW_AUTO_BOOKING, False)
    ):
        _LOGGER.warning(
            "Planet Fitness España entry %s has allow_auto_booking=True while master "
            "allow_booking_writes=False; all write operations remain blocked until "
            "allow_booking_writes is explicitly enabled",
            entry.entry_id,
        )
    # auto_cleanup=True automatically detaches this isolated session on config entry unload
    session = async_create_clientsession(
        hass, cookie_jar=aiohttp.CookieJar(unsafe=False)
    )
    client = PlanetFitnessClient(
        session,
        email=entry.data.get(CONF_EMAIL) if member_mode else None,
        password=entry.data.get(CONF_PASSWORD) if member_mode else None,
        owns_session=False,
        expected_account_hash=(entry.data.get(CONF_ACCOUNT_HASH) or "") if member_mode else None,
    )

    club = ClubCoordinator(hass, entry, client)
    bookings = BookingsCoordinator(hass, entry, client) if member_mode else None
    watches = WatchManager(
        hass,
        entry.entry_id,
        studio_id=int(entry.data[CONF_STUDIO_ID]),
        studio_name=str(
            entry.data.get(CONF_STUDIO_NAME, f"Club {entry.data[CONF_STUDIO_ID]}")
        ),
        zone_id=str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE)),
        account_hash=entry.data.get(CONF_ACCOUNT_HASH),
    )
    await watches.async_load()
    confirmations = ConfirmationStore()
    cuts = CutsCoordinator(
        hass,
        entry,
        client,
        club,
        bookings_coordinator=bookings,
        watches=watches,
    )
    cuts.refresh_adaptive_interval()
    courses = CoursesCoordinator(hass, entry, client)
    attendance = (
        AttendanceCoordinator(hass, entry, client)
        if is_attendance_enabled(entry)
        else None
    )

    # First refresh of club details validates connectivity (and auth in member mode)
    try:
        await club.async_config_entry_first_refresh()
    except Exception:
        await client.async_close()
        raise

    # Refresh bookings before cuts when in member mode so smart alerts know current bookings
    for secondary in (bookings, cuts, courses, attendance):
        if secondary is None:
            continue
        try:
            await secondary.async_refresh()
            if isinstance(secondary.last_exception, ConfigEntryAuthFailed):
                raise secondary.last_exception
        except ConfigEntryAuthFailed:
            cuts.async_cancel_cooldown_wakeup()
            await client.async_close()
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
        watches=watches,
        confirmations=confirmations,
        studio_id=int(entry.data[CONF_STUDIO_ID]),
        studio_name=str(
            club.data.detail.name
            if club.data
            else entry.data.get(CONF_STUDIO_NAME, f"Club {entry.data[CONF_STUDIO_ID]}")
        ),
        is_member_mode=member_mode,
    )

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    await async_register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: PlanetFitnessConfigEntry
) -> bool:
    """Unload a Planet Fitness España config entry cleanly and close its session."""
    if hasattr(entry, "runtime_data") and entry.runtime_data is not None:
        entry.runtime_data.watches.closing = True
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        if hasattr(entry, "runtime_data") and entry.runtime_data is not None:
            entry.runtime_data.cuts.async_cancel_cooldown_wakeup()
            entry.runtime_data.confirmations.clear_entry(entry.entry_id)
            await entry.runtime_data.client.async_close()
        remaining = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id
            and hasattr(e, "runtime_data")
            and e.runtime_data is not None
        ]
        if not remaining:
            await async_unregister_services(hass)
    return unload_ok


async def async_remove_entry(
    hass: HomeAssistant, entry: PlanetFitnessConfigEntry
) -> None:
    """Clean up persisted slot/watch storage and write locks when an entry is deleted."""
    release_write_lock(entry.entry_id)
    store: Store[dict] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.cuts_slots")
    await store.async_remove()
    watch_store_v1: Store[dict] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.watches")
    await watch_store_v1.async_remove()
    watch_store_v2: Store[dict] = Store(hass, 2, f"{DOMAIN}.{entry.entry_id}.watches")
    await watch_store_v2.async_remove()
    watch_store_v3: Store[dict] = Store(hass, 3, f"{DOMAIN}.{entry.entry_id}.watches")
    await watch_store_v3.async_remove()


async def _async_reload_entry(
    hass: HomeAssistant, entry: PlanetFitnessConfigEntry
) -> None:
    """Reload entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
