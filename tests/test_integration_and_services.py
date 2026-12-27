"""End-to-end Home Assistant tests: entities, deduplication, services, diagnostics, reload."""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.planet_fitness_es import async_migrate_entry
from custom_components.planet_fitness_es.api import PlanetFitnessTransientError
from custom_components.planet_fitness_es.const import (
    AUTH_MODE_MEMBER,
    AUTH_MODE_PUBLIC,
    CONF_ACCOUNT_HASH,
    CONF_ALLOW_BOOKING_WRITES,
    CONF_AUTH_MODE,
    CONF_BENEFIT_IDS,
    CONF_EMAIL,
    CONF_ENABLE_ATTENDANCE,
    CONF_PASSWORD,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    DOMAIN,
    EVENT_SLOT_AVAILABLE,
    SERVICE_BOOK_APPOINTMENT,
    SERVICE_CANCEL_BOOKING,
    SERVICE_CHECK_AVAILABILITY,
    SERVICE_LIST_BOOKINGS,
)
from custom_components.planet_fitness_es.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.planet_fitness_es.models import (
    CancellationPolicyStatus,
    CancellationRule,
)

from .conftest import (
    DEMO_BENEFIT_MEN_ID,
    DEMO_STUDIO_2_ID,
    DEMO_STUDIO_2_NAME,
    DEMO_STUDIO_ID,
    DEMO_STUDIO_NAME,
    build_mock_client,
    make_availability,
    make_booking,
    make_slot,
)


def _member_entry(*, allow_writes: bool = False, attendance: bool = False) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"member:{DEMO_STUDIO_ID}:abcdef0123456789",
        data={
            CONF_AUTH_MODE: AUTH_MODE_MEMBER,
            CONF_EMAIL: "private-user@example.com",
            CONF_PASSWORD: "super-secret-password-999",
            CONF_ACCOUNT_HASH: "abcdef0123456789",
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
        options={
            CONF_ALLOW_BOOKING_WRITES: allow_writes,
            CONF_ENABLE_ATTENDANCE: attendance,
        },
    )


@pytest.mark.asyncio
async def test_setup_reload_unload_and_failure_isolation(hass: HomeAssistant) -> None:
    """An error in PF Cuts must not break club, hours, or classes entities."""
    client = build_mock_client(member_mode=False)
    client.async_get_benefit_availability = AsyncMock(
        side_effect=PlanetFitnessTransientError("cuts endpoint down")
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"club:{DEMO_STUDIO_ID}",
        data={
            CONF_AUTH_MODE: AUTH_MODE_PUBLIC,
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Club open binary sensor and classes calendar loaded despite PF Cuts failing
        assert hass.states.get("binary_sensor.planet_fitness_club_demo_madrid_club_open") is not None
        assert hass.states.get("calendar.planet_fitness_club_demo_madrid_club_classes") is not None
        # Cuts sensors are unavailable due to transient error
        cuts_state = hass.states.get(
            "binary_sensor.planet_fitness_club_demo_madrid_servicio_200001_available"
        )
        assert cuts_state is not None and cuts_state.state == "unavailable"

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert not hass.services.has_service(DOMAIN, SERVICE_CHECK_AVAILABILITY)


@pytest.mark.asyncio
async def test_slot_alert_deduplication_across_reload_network_and_reappear(
    hass: HomeAssistant,
) -> None:
    """Verify no duplicate alerts on poll/reload/network recovery, and fire on reappear."""
    slot_a = make_slot(hours_from_now=24)
    slot_b = make_slot(hours_from_now=48)

    client = build_mock_client(member_mode=False, slots=(slot_a,))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"club:{DEMO_STUDIO_ID}",
        data={
            CONF_AUTH_MODE: AUTH_MODE_PUBLIC,
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
    )
    entry.add_to_hass(hass)

    fired: list[Event] = []
    hass.bus.async_listen(EVENT_SLOT_AVAILABLE, fired.append)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        # Initial seed must not spam existing slots
        assert len(fired) == 0

        # 1. Repeated poll with same slot_a -> no event
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 0

        # 2. Reload entry (simulating reload/restart with persisted Store) -> no event
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert len(fired) == 0

        # 3. Transient network error followed by recovery with same slot_a -> no duplicate
        client.async_get_benefit_availability = AsyncMock(
            side_effect=PlanetFitnessTransientError("offline")
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot_a,))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 0

        # 4. New slot_b appears -> fires ONCE
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot_a, slot_b))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 1
        assert fired[0].data["slot_key"] == slot_b.stable_key
        assert "private-user" not in json.dumps(fired[0].data)

        # 5. slot_b disappears, then reappears -> fires again cleanly
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot_a,))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 1

        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot_a, slot_b))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 2


@pytest.mark.asyncio
async def test_services_safeguards_booking_reconciliation_and_cancellation(
    hass: HomeAssistant,
) -> None:
    """Verify opt-in gate, confirmation validation, reconciliation, and cancellation rules."""
    slot = make_slot(hours_from_now=36)
    booked = make_booking(
        booking_id="bk-new-1",
        numeric_id=777,
        title="PF Cuts Hombre",
        start=slot.start,
        end=slot.end,
    )

    # First test with allow_booking_writes=False (default) -> writes must be rejected
    client = build_mock_client(member_mode=True, slots=(slot,), bookings=[])
    entry = _member_entry(allow_writes=False, attendance=True)
    entry.add_to_hass(hass)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Attendance sensors exist in registry and are DISABLED by default
        reg = er.async_get(hass)
        att_entries = [
            e
            for e in er.async_entries_for_config_entry(reg, entry.entry_id)
            if "attendance_" in e.unique_id
        ]
        assert len(att_entries) == 6
        assert all(e.disabled_by is er.RegistryEntryDisabler.INTEGRATION for e in att_entries)

        # Read-only check_availability works with response
        avail_resp = await hass.services.async_call(
            DOMAIN,
            SERVICE_CHECK_AVAILABILITY,
            {"horizon_days": 7},
            blocking=True,
            return_response=True,
        )
        assert avail_resp["club_name"] == DEMO_STUDIO_NAME
        assert avail_resp["services"][0]["slots_count"] == 1

        # Booking rejected when writes disabled
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_BOOK_APPOINTMENT,
                {
                    "club_name": DEMO_STUDIO_NAME,
                    "benefit_id": DEMO_BENEFIT_MEN_ID,
                    "service_name": "PF Cuts Hombre",
                    "start_datetime": slot.raw_start,
                    "end_datetime": slot.raw_end,
                    "acknowledged_cost": 0.0,
                    "acknowledged_terms": True,
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        # Enable writes and reload
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_ALLOW_BOOKING_WRITES: True}
        )
        await hass.async_block_till_done()

        # Cost mismatch rejected
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_BOOK_APPOINTMENT,
                {
                    "club_name": DEMO_STUDIO_NAME,
                    "benefit_id": DEMO_BENEFIT_MEN_ID,
                    "service_name": "PF Cuts Hombre",
                    "start_datetime": slot.raw_start,
                    "end_datetime": slot.raw_end,
                    "acknowledged_cost": 9.99,
                    "acknowledged_terms": True,
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        # Uncertain write error reconciled against Mis reservas -> succeeds if present!
        client.async_book_single_appointment = AsyncMock(
            side_effect=PlanetFitnessTransientError("timeout after commit")
        )
        client.async_get_bookings = AsyncMock(side_effect=[[], [booked], [booked]])
        res = await hass.services.async_call(
            DOMAIN,
            SERVICE_BOOK_APPOINTMENT,
            {
                "club_name": DEMO_STUDIO_NAME,
                "benefit_id": DEMO_BENEFIT_MEN_ID,
                "service_name": "PF Cuts Hombre",
                "start_datetime": slot.raw_start,
                "end_datetime": slot.raw_end,
                "acknowledged_cost": 0.0,
                "acknowledged_terms": True,
                "confirm": True,
            },
            blocking=True,
            return_response=True,
        )
        assert res["confirmed"] is True
        assert res["booking_id"] == "bk-new-1"

        # List bookings works
        client.async_get_bookings = AsyncMock(return_value=[booked])
        listed = await hass.services.async_call(
            DOMAIN, SERVICE_LIST_BOOKINGS, {}, blocking=True, return_response=True
        )
        assert listed["bookings_count"] == 1

        # Cancellation blocked when deadline passed
        client.async_get_cancellation_rule = AsyncMock(
            return_value=CancellationRule(
                status=CancellationPolicyStatus.DEADLINE_EXPIRED, can_cancel=False
            )
        )
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_CANCEL_BOOKING,
                {"booking_id": "bk-new-1", "confirm": True},
                blocking=True,
                return_response=True,
            )

        # Cancellation succeeds and verifies removal from Mis reservas
        client.async_get_cancellation_rule = AsyncMock(
            return_value=CancellationRule(
                status=CancellationPolicyStatus.ALLOWED, can_cancel=True
            )
        )
        client.async_get_bookings = AsyncMock(side_effect=[[booked], [], []])
        canceled = await hass.services.async_call(
            DOMAIN,
            SERVICE_CANCEL_BOOKING,
            {"booking_id": "bk-new-1", "confirm": True},
            blocking=True,
            return_response=True,
        )
        assert canceled["confirmed"] is True

        # Cancellation fails if booking still present after DELETE
        client.async_get_bookings = AsyncMock(return_value=[booked])
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_CANCEL_BOOKING,
                {"booking_id": "bk-new-1", "confirm": True},
                blocking=True,
                return_response=True,
            )


@pytest.mark.asyncio
async def test_multi_club_isolation_diagnostics_redaction_and_migration(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify multiple clubs stay isolated, diagnostics/logs hide secrets, and migration works."""
    c1 = build_mock_client(member_mode=True, studio_id=DEMO_STUDIO_ID, studio_name=DEMO_STUDIO_NAME)
    c2 = build_mock_client(member_mode=False, studio_id=DEMO_STUDIO_2_ID, studio_name=DEMO_STUDIO_2_NAME)

    e1 = _member_entry()
    e2 = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"club:{DEMO_STUDIO_2_ID}",
        data={
            CONF_AUTH_MODE: AUTH_MODE_PUBLIC,
            CONF_STUDIO_ID: DEMO_STUDIO_2_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_2_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
    )
    e1.add_to_hass(hass)
    e2.add_to_hass(hass)

    with (
        caplog.at_level(logging.DEBUG),
        patch(
            "custom_components.planet_fitness_es.PlanetFitnessClient",
            side_effect=[c1, c2],
        ),
    ):
        assert await hass.config_entries.async_setup(e1.entry_id)
        await hass.async_block_till_done()
        assert e1.state is ConfigEntryState.LOADED
        assert e2.state is ConfigEntryState.LOADED
        assert hass.states.get("calendar.planet_fitness_club_demo_madrid_my_bookings") is not None
        assert hass.states.get("calendar.planet_fitness_club_norte_valencia_club_classes") is not None
        assert hass.states.get("calendar.planet_fitness_club_norte_valencia_my_bookings") is None

        # Both clubs exist independently; service without entry_id asks for disambiguation
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_CHECK_AVAILABILITY,
                {},
                blocking=True,
                return_response=True,
            )

        # Diagnostics must redact all secrets & personal identifiers
        diag = await async_get_config_entry_diagnostics(hass, e1)
        dumped = json.dumps(diag)
        assert "private-user@example.com" not in dumped
        assert "super-secret-password-999" not in dumped
        assert "abcdef0123456789" not in dumped
        assert "bk-demo-1" not in dumped

        # Logs must never leak credentials
        assert "super-secret-password-999" not in caplog.text
        assert "private-user@example.com" not in caplog.text

        # Migration accepts v1 and rejects future downgrade
        assert await async_migrate_entry(hass, e1) is True
        future_entry = MockConfigEntry(domain=DOMAIN, version=99, data={})
        assert await async_migrate_entry(hass, future_entry) is False
