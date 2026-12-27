"""Base entity definitions for Planet Fitness España."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PlanetFitnessConfigEntry, _BasePFCoordinator


class PlanetFitnessEntity(CoordinatorEntity[_BasePFCoordinator]):
    """Common base entity with opaque identifiers and shared club device."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: _BasePFCoordinator,
        entry: PlanetFitnessConfigEntry,
        unique_suffix: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        base_id = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{base_id}_{unique_suffix}"
        runtime = entry.runtime_data
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, base_id)},
            name=f"Planet Fitness {runtime.studio_name}",
            manufacturer="Planet Fitness España",
            model=(
                "Cuenta de socio" if runtime.is_member_mode else "Club público"
            ),
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://miembro.planetfitness.es/selfservice/overview",
        )
