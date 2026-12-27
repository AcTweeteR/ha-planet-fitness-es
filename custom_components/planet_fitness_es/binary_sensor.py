"""Binary sensor entities for Planet Fitness España."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time

from .coordinator import ClubCoordinator, CutsCoordinator, PlanetFitnessConfigEntry
from .entity import PlanetFitnessEntity
from .hours import build_club_hours
from .models import BenefitAvailability, parse_zone


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlanetFitnessConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Planet Fitness España binary sensors."""
    runtime = entry.runtime_data
    entities: list[BinarySensorEntity] = [
        ClubOpenBinarySensor(runtime.club, entry),
    ]
    benefit_ids = sorted((runtime.cuts.data or {}).keys()) or list(
        runtime.cuts.benefit_ids
    )
    entities.extend(
        CutsAvailableBinarySensor(runtime.cuts, entry, benefit_id)
        for benefit_id in benefit_ids
    )

    async_add_entities(entities)


class ClubOpenBinarySensor(PlanetFitnessEntity, BinarySensorEntity):
    """Indicates whether the configured club is currently open (exact transitions)."""

    _attr_device_class = BinarySensorDeviceClass.OPENING
    _attr_translation_key = "club_open"

    def __init__(
        self, coordinator: ClubCoordinator, entry: PlanetFitnessConfigEntry
    ) -> None:
        super().__init__(coordinator, entry, "club_open")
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

    @property
    def is_on(self) -> bool | None:
        snap = self.coordinator.data
        if not snap:
            return None
        tz = parse_zone(snap.detail.zone_id)
        hours = build_club_hours(
            snap.detail.opening_hours, snap.detail.closing_periods
        )
        return hours.is_open_at(datetime.now(tz))


class CutsAvailableBinarySensor(PlanetFitnessEntity, BinarySensorEntity):
    """Indicates whether bookable PF Cuts slots are currently available."""

    _attr_icon = "mdi:content-cut"
    _attr_translation_key = "cuts_available"

    def __init__(
        self,
        coordinator: CutsCoordinator,
        entry: PlanetFitnessConfigEntry,
        benefit_id: int,
    ) -> None:
        super().__init__(coordinator, entry, f"benefit_{benefit_id}_available")
        self._benefit_id = benefit_id
        avail = self._availability
        label = avail.benefit_name if avail else f"Servicio {benefit_id}"
        self._attr_translation_placeholders = {"service": label}

    @property
    def _availability(self) -> BenefitAvailability | None:
        data = self.coordinator.data
        return data.get(self._benefit_id) if isinstance(data, dict) else None

    @property
    def available(self) -> bool:
        return super().available and self._availability is not None

    @property
    def is_on(self) -> bool | None:
        avail = self._availability
        return avail.available if avail else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        avail = self._availability
        if not avail:
            return {}
        return {
            "service_name": avail.benefit_name,
            "status": avail.status.value,
            "slots_in_window": len(avail.slots),
            "booking_portal_link": avail.booking_url,
        }
