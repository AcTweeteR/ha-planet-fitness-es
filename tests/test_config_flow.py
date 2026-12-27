"""Tests for Planet Fitness España config, options, reconfigure, and reauth flows."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.planet_fitness_es.api import (
    PlanetFitnessAuthError,
    PlanetFitnessPermissionError,
    PlanetFitnessTransientError,
)
from custom_components.planet_fitness_es.const import (
    AUTH_MODE_MEMBER,
    AUTH_MODE_PUBLIC,
    CONF_ACCOUNT_HASH,
    CONF_ALLOW_BOOKING_WRITES,
    CONF_AUTH_MODE,
    CONF_BENEFIT_IDS,
    CONF_CLUB_SCAN_INTERVAL,
    CONF_COURSES_SCAN_INTERVAL,
    CONF_CUTS_SCAN_INTERVAL,
    CONF_EMAIL,
    CONF_ENABLE_ATTENDANCE,
    CONF_HORIZON_DAYS,
    CONF_PASSWORD,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    DOMAIN,
)

from .conftest import (
    DEMO_BENEFIT_MEN_ID,
    DEMO_BENEFIT_WOMEN_ID,
    DEMO_STUDIO_ID,
    DEMO_STUDIO_NAME,
    build_mock_client,
)


@pytest.mark.asyncio
async def test_public_user_flow_and_duplicate_abort(hass: HomeAssistant) -> None:
    mock_client = build_mock_client(member_mode=False)
    with (
        patch(
            "custom_components.planet_fitness_es.config_flow.PlanetFitnessClient",
            return_value=mock_client,
        ),
        patch(
            "custom_components.planet_fitness_es.async_setup_entry", return_value=True
        ),
    ):
        r1 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert r1["type"] is FlowResultType.FORM and r1["step_id"] == "user"

        r2 = await hass.config_entries.flow.async_configure(
            r1["flow_id"], {CONF_AUTH_MODE: AUTH_MODE_PUBLIC}
        )
        assert r2["type"] is FlowResultType.FORM and r2["step_id"] == "club"

        r3 = await hass.config_entries.flow.async_configure(
            r2["flow_id"], {CONF_STUDIO_ID: str(DEMO_STUDIO_ID)}
        )
        assert r3["type"] is FlowResultType.FORM and r3["step_id"] == "services"

        r4 = await hass.config_entries.flow.async_configure(
            r3["flow_id"], {CONF_BENEFIT_IDS: [str(DEMO_BENEFIT_MEN_ID)]}
        )
        assert r4["type"] is FlowResultType.CREATE_ENTRY
        assert r4["data"][CONF_STUDIO_ID] == DEMO_STUDIO_ID
        assert r4["data"][CONF_BENEFIT_IDS] == [DEMO_BENEFIT_MEN_ID]

        # Duplicate club must abort cleanly
        d1 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        d2 = await hass.config_entries.flow.async_configure(
            d1["flow_id"], {CONF_AUTH_MODE: AUTH_MODE_PUBLIC}
        )
        d3 = await hass.config_entries.flow.async_configure(
            d2["flow_id"], {CONF_STUDIO_ID: str(DEMO_STUDIO_ID)}
        )
        d4 = await hass.config_entries.flow.async_configure(
            d3["flow_id"], {CONF_BENEFIT_IDS: [str(DEMO_BENEFIT_MEN_ID)]}
        )
        assert d4["type"] is FlowResultType.ABORT
        assert d4["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_member_flow_errors_and_opaque_unique_id(hass: HomeAssistant) -> None:
    mock_client = build_mock_client(member_mode=True)
    mock_client.async_verify_member_account = AsyncMock(
        side_effect=[
            PlanetFitnessAuthError("bad"),
            PlanetFitnessPermissionError("denied"),
            PlanetFitnessTransientError("down"),
            ("opaque1234567890", DEMO_STUDIO_ID),
        ]
    )
    with (
        patch(
            "custom_components.planet_fitness_es.config_flow.PlanetFitnessClient",
            return_value=mock_client,
        ),
        patch(
            "custom_components.planet_fitness_es.async_setup_entry", return_value=True
        ),
    ):
        r1 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        r2 = await hass.config_entries.flow.async_configure(
            r1["flow_id"], {CONF_AUTH_MODE: AUTH_MODE_MEMBER}
        )
        assert r2["step_id"] == "credentials"

        for expected_err in ("invalid_auth", "forbidden", "cannot_connect"):
            res = await hass.config_entries.flow.async_configure(
                r2["flow_id"],
                {CONF_EMAIL: "user@example.com", CONF_PASSWORD: "wrong"},
            )
            assert res["type"] is FlowResultType.FORM
            assert res["errors"]["base"] == expected_err

        r3 = await hass.config_entries.flow.async_configure(
            r2["flow_id"],
            {CONF_EMAIL: "user@example.com", CONF_PASSWORD: "good-password"},
        )
        assert r3["step_id"] == "club"
        r4 = await hass.config_entries.flow.async_configure(
            r3["flow_id"], {CONF_STUDIO_ID: str(DEMO_STUDIO_ID)}
        )
        r5 = await hass.config_entries.flow.async_configure(
            r4["flow_id"], {CONF_BENEFIT_IDS: [str(DEMO_BENEFIT_MEN_ID), str(DEMO_BENEFIT_WOMEN_ID)]}
        )
        assert r5["type"] is FlowResultType.CREATE_ENTRY
        entry = r5["result"]
        assert entry.unique_id == f"member:{DEMO_STUDIO_ID}:opaque1234567890"
        assert "user@example.com" not in (entry.unique_id or "")


@pytest.mark.asyncio
async def test_reauth_reconfigure_and_options_flow(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"member:{DEMO_STUDIO_ID}:opaque1234567890",
        data={
            CONF_AUTH_MODE: AUTH_MODE_MEMBER,
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "old",
            CONF_ACCOUNT_HASH: "opaque1234567890",
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
    )
    entry.add_to_hass(hass)

    mock_client = build_mock_client(member_mode=True)
    mock_client.async_verify_member_account = AsyncMock(
        side_effect=[
            ("different9999999", DEMO_STUDIO_ID),
            ("opaque1234567890", DEMO_STUDIO_ID),
        ]
    )

    with (
        patch(
            "custom_components.planet_fitness_es.config_flow.PlanetFitnessClient",
            return_value=mock_client,
        ),
        patch(
            "custom_components.planet_fitness_es.async_setup_entry", return_value=True
        ),
    ):
        # Reauth rejects wrong account then succeeds with matching account
        ra = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
            data=entry.data,
        )
        assert ra["step_id"] == "reauth_confirm"
        ra_bad = await hass.config_entries.flow.async_configure(
            ra["flow_id"],
            {CONF_EMAIL: "other@example.com", CONF_PASSWORD: "pw"},
        )
        assert ra_bad["errors"]["base"] == "wrong_account"

        ra_ok = await hass.config_entries.flow.async_configure(
            ra["flow_id"],
            {CONF_EMAIL: "user@example.com", CONF_PASSWORD: "new-password"},
        )
        assert ra_ok["type"] is FlowResultType.ABORT
        assert ra_ok["reason"] == "reauth_successful"
        assert entry.data[CONF_PASSWORD] == "new-password"

        # Reconfigure updates monitored services cleanly
        rc = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        assert rc["step_id"] == "reconfigure"
        rc_services = await hass.config_entries.flow.async_configure(
            rc["flow_id"],
            {CONF_AUTH_MODE: AUTH_MODE_MEMBER, "change_club": False},
        )
        assert rc_services["step_id"] == "services"
        rc_done = await hass.config_entries.flow.async_configure(
            rc_services["flow_id"],
            {CONF_BENEFIT_IDS: [str(DEMO_BENEFIT_WOMEN_ID)]},
        )
        assert rc_done["type"] is FlowResultType.ABORT
        assert rc_done["reason"] == "reconfigure_successful"
        assert entry.data[CONF_BENEFIT_IDS] == [DEMO_BENEFIT_WOMEN_ID]

        # Options flow rejects invalid time range then updates intervals, filters, and opt-in switches
        opt = await hass.config_entries.options.async_init(entry.entry_id)
        opt_bad = await hass.config_entries.options.async_configure(
            opt["flow_id"],
            {
                CONF_CUTS_SCAN_INTERVAL: 15,
                CONF_HORIZON_DAYS: 21,
                "cuts_weekdays": ["mon"],
                "cuts_time_from": "22:00",
                "cuts_time_to": "08:00",
                CONF_CLUB_SCAN_INTERVAL: 20,
                CONF_COURSES_SCAN_INTERVAL: 90,
                "bookings_scan_interval": 10,
                CONF_ALLOW_BOOKING_WRITES: False,
                CONF_ENABLE_ATTENDANCE: False,
            },
        )
        assert opt_bad["type"] is FlowResultType.FORM
        assert opt_bad["errors"]["base"] == "invalid_time_range"

        opt_done = await hass.config_entries.options.async_configure(
            opt["flow_id"],
            {
                CONF_CUTS_SCAN_INTERVAL: 15,
                CONF_HORIZON_DAYS: 21,
                "cuts_weekdays": ["mon", "tue", "wed", "thu", "fri"],
                "cuts_time_from": "17:00",
                "cuts_time_to": "21:00",
                CONF_CLUB_SCAN_INTERVAL: 20,
                CONF_COURSES_SCAN_INTERVAL: 90,
                "bookings_scan_interval": 10,
                CONF_ALLOW_BOOKING_WRITES: True,
                CONF_ENABLE_ATTENDANCE: True,
            },
        )
        assert opt_done["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options[CONF_HORIZON_DAYS] == 21
        assert entry.options["cuts_weekdays"] == ["mon", "tue", "wed", "thu", "fri"]
        assert entry.options[CONF_ALLOW_BOOKING_WRITES] is True
