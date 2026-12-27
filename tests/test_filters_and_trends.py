"""Tests for Release 0.2.0: PF Cuts weekday/time filters, occupancy trends, and v1->v2 migration."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pytest
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.planet_fitness_es import async_migrate_entry
from custom_components.planet_fitness_es.const import (
    ALL_WEEKDAYS,
    AUTH_MODE_PUBLIC,
    CONF_AUTH_MODE,
    CONF_BENEFIT_IDS,
    CONF_CUTS_TIME_FROM,
    CONF_CUTS_TIME_TO,
    CONF_CUTS_WEEKDAYS,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DOMAIN,
    EVENT_SLOT_AVAILABLE,
    SERVICE_CHECK_AVAILABILITY,
)
from custom_components.planet_fitness_es.models import (
    AppointmentSlot,
    SlotFilter,
    UtilizationHour,
    parse_zone,
)
from custom_components.planet_fitness_es.trend import (
    OccupancySample,
    OccupancyTrend,
    find_quietest_hour,
    measure_occupancy_trend,
    prune_samples,
)

from .conftest import (
    DEMO_BENEFIT_MEN_ID,
    DEMO_STUDIO_ID,
    DEMO_STUDIO_NAME,
    build_mock_client,
)


def _slot_at(year: int, month: int, day: int, hour: int, minute: int = 0) -> AppointmentSlot:
    tz = parse_zone("Europe/Madrid")
    st = datetime(year, month, day, hour, minute, tzinfo=tz)
    en = datetime(year, month, day, hour, minute + 20, tzinfo=tz)
    return AppointmentSlot(
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start=st,
        end=en,
        raw_start=f"{st.isoformat()}[Europe/Madrid]",
        raw_end=f"{en.isoformat()}[Europe/Madrid]",
        resource_ids=(10,),
    )


def test_slot_filter_weekdays_and_time_window() -> None:
    # 2027-01-04 is Monday; 2027-01-09 is Saturday
    mon_morning = _slot_at(2027, 1, 4, 9, 0)
    mon_evening = _slot_at(2027, 1, 4, 18, 20)
    sat_evening = _slot_at(2027, 1, 9, 18, 20)

    flt = SlotFilter(
        weekdays=("mon", "tue", "wed", "thu", "fri"),
        time_from="17:00",
        time_to="21:00",
    )
    assert flt.is_active is True
    assert flt.matches(mon_morning) is False
    assert flt.matches(mon_evening) is True
    assert flt.matches(sat_evening) is False

    default_flt = SlotFilter()
    assert default_flt.is_active is False
    assert default_flt.matches(sat_evening) is True


def test_occupancy_trend_and_quietest_hour() -> None:
    # Rising trend
    rising = measure_occupancy_trend(
        [
            OccupancySample(0.0, 20),
            OccupancySample(1800.0, 30),
            OccupancySample(3600.0, 40),
        ]
    )
    assert rising.established is True
    assert rising.direction == OccupancyTrend.RISING
    assert rising.gradient_per_hour == 20.0

    # Falling trend
    falling = measure_occupancy_trend(
        [
            OccupancySample(0.0, 60),
            OccupancySample(1800.0, 50),
            OccupancySample(3600.0, 40),
        ]
    )
    assert falling.direction == OccupancyTrend.FALLING

    # Hysteresis holds previous direction inside deadband
    held = measure_occupancy_trend(
        [OccupancySample(0.0, 40), OccupancySample(3600.0, 41)],
        min_gradient=5.0,
        previous=OccupancyTrend.FALLING,
    )
    assert held.direction == OccupancyTrend.FALLING

    # Prune retains at least 2 samples
    pruned = prune_samples(
        [OccupancySample(0.0, 10), OccupancySample(500.0, 15)],
        now=20000.0,
        window_seconds=3600.0,
    )
    assert len(pruned) == 2

    # Quietest hour helper
    hours = (
        UtilizationHour(hour=9, percentage=25, is_historic=True),
        UtilizationHour(hour=14, percentage=18, is_historic=True),
        UtilizationHour(hour=19, percentage=80, is_historic=True),
    )
    quiet = find_quietest_hour(hours, after_hour=10)
    assert quiet is not None and quiet.hour == 14 and quiet.percentage == 18


@pytest.mark.asyncio
async def test_filtered_coordinator_events_service_and_v1_to_v2_migration(
    hass: HomeAssistant,
) -> None:
    """Verify v1->v2 migration preserves entity IDs and filters control sensors, alerts, and service."""
    mon_morning = _slot_at(2027, 1, 4, 9, 0)
    mon_evening = _slot_at(2027, 1, 4, 18, 20)

    # Start as a v1 entry (simulating upgrade from 0.1.0 -> 0.2.0)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id=f"club:{DEMO_STUDIO_ID}",
        data={
            CONF_AUTH_MODE: AUTH_MODE_PUBLIC,
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
        options={},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert entry.version == 3
    assert entry.options[CONF_CUTS_WEEKDAYS] == list(ALL_WEEKDAYS)
    assert entry.options[CONF_CUTS_TIME_FROM] == DEFAULT_CUTS_TIME_FROM
    assert entry.options[CONF_CUTS_TIME_TO] == DEFAULT_CUTS_TIME_TO

    # Now narrow filter to weekday evenings only
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_CUTS_WEEKDAYS: ["mon", "tue", "wed", "thu", "fri"],
            CONF_CUTS_TIME_FROM: "17:00",
            CONF_CUTS_TIME_TO: "21:00",
        },
    )

    client = build_mock_client(
        member_mode=False, slots=(mon_morning,), occupancy_revealed=True
    )
    fired: list[Event] = []
    hass.bus.async_listen(EVENT_SLOT_AVAILABLE, fired.append)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Morning slot is excluded by evening filter, but total_unfiltered_slots == 1
        avail = entry.runtime_data.cuts.data[DEMO_BENEFIT_MEN_ID]
        assert len(avail.slots) == 0
        assert avail.total_unfiltered_slots == 1
        assert avail.active_filter["active"] is True

        # Entity IDs remain identical to 0.1.0 (opaque unique_id preserved)
        reg = er.async_get(hass)
        unique_ids = {
            e.unique_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        }
        assert f"club:{DEMO_STUDIO_ID}_club_open" in unique_ids
        assert f"club:{DEMO_STUDIO_ID}_benefit_{DEMO_BENEFIT_MEN_ID}_next_slot" in unique_ids

        # When an evening slot appears, event fires ONLY for the matching slot
        client.async_get_benefit_availability.side_effect = None
        client.async_get_benefit_availability.return_value = (
            build_mock_client(slots=(mon_morning, mon_evening))
            .async_get_benefit_availability.side_effect(
                DEMO_STUDIO_ID, DEMO_BENEFIT_MEN_ID
            )
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 1
        assert fired[0].data["slot_key"] == mon_evening.stable_key

        # check_availability service supports ad-hoc weekday/time filters
        resp = await hass.services.async_call(
            DOMAIN,
            SERVICE_CHECK_AVAILABILITY,
            {
                "weekdays": ["mon"],
                "time_from": "08:00",
                "time_to": "12:00",
            },
            blocking=True,
            return_response=True,
        )
        assert resp["services"][0]["slots_count"] == 1
        assert resp["services"][0]["total_unfiltered_slots"] == 2
