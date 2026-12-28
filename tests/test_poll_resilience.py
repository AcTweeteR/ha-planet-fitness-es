"""Adaptive scheduler and transport regressions. All requests terminate in this file."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.planet_fitness_es.api import (
    PlanetFitnessAuthError,
    PlanetFitnessClient,
    PlanetFitnessPermissionError,
    PlanetFitnessRateLimitError,
    PlanetFitnessTransientError,
    PlanetFitnessUnexpectedResponseError,
    _parse_retry_after,
)
from custom_components.planet_fitness_es.coordinator import (
    ClubCoordinator,
    CutsCoordinator,
)
from custom_components.planet_fitness_es.watches import WatchManager

from .conftest import DEMO_BENEFIT_MEN_ID, DEMO_STUDIO_ID, DEMO_STUDIO_NAME
from .test_api import _FakeResponse, _make_session
from .test_autonomous_050 import _member_entry

MADRID = ZoneInfo("Europe/Madrid")


def _manager(hass, entry_id):
    return WatchManager(
        hass, entry_id, studio_id=DEMO_STUDIO_ID, studio_name=DEMO_STUDIO_NAME,
        zone_id="Europe/Madrid", account_hash="0123456789abcdef",
    )


@pytest.mark.parametrize(
    ("now", "offset", "weekdays", "expected"),
    [
        ("2027-01-01T10:00", 2, (), 10),  # Calendar +2 but 54 hours
        ("2027-01-01T16:00", 2, (), 5),
        ("2027-01-01T10:00", 7, (), 15),
        ("2027-01-01T16:00", 7, (), 10),
        ("2027-03-26T15:15", 2, (), 5),   # Spring: 47h45
        ("2027-10-29T16:15", 2, (), 10),  # Autumn: 48h45
        ("2027-01-01T10:00", 0, ("thu",), 10),
        ("2027-01-01T10:00", 34, (), 15),
    ],
)
async def test_elapsed_time_to_eligible_window(hass, now, offset, weekdays, expected):
    local = datetime.fromisoformat(now).replace(tzinfo=MADRID)
    wm = _manager(hass, "elapsed")
    start = local.date() + timedelta(days=offset)
    await wm.async_create(
        label="Eligible", benefit_id=DEMO_BENEFIT_MEN_ID, start_date=start,
        end_date=start + timedelta(days=6), time_from="16:00", time_to="18:00",
        now_utc=local.astimezone(UTC), **({"weekdays": weekdays} if weekdays else {}),
    )
    assert wm.recommended_poll_interval_minutes(local, default_interval=10) == expected
    assert wm.recommended_poll_interval_minutes(local, default_interval=19, adaptive_enabled=False) == 19
    assert wm.required_query_horizon(local, base_horizon_days=2) == (2 if offset == 34 else offset + 7)


def test_retry_after_obeys_dates_and_no_five_minute_truncation():
    assert _parse_retry_after("3600") == 3600
    deadline = datetime.now(UTC) + timedelta(hours=2)
    assert 7197 < _parse_retry_after(format_datetime(deadline, usegmt=True)) <= 7200
    for invalid in ("", "NaN", "inf", "malformed"):
        assert _parse_retry_after(invalid) is None


async def test_three_simultaneous_expired_sessions_can_reauthenticate():
    barrier = asyncio.Barrier(3)
    logins = 0

    class Expired(_FakeResponse):
        async def __aenter__(self):
            await barrier.wait()
            return self

    def request(method, url, **kwargs):
        nonlocal logins
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(body={"tenantName": "demo"})
        if url.endswith("/login"):
            logins += 1
            return _FakeResponse(body={"token": "demo"})
        return Expired(401) if logins == 1 else _FakeResponse(body=[])

    client = PlanetFitnessClient(_make_session(request), email="user@example.com", password="demo")
    await client.async_login()
    async with asyncio.timeout(2):
        results = await asyncio.gather(*(client._request_json("GET", "/demo", require_auth=True) for _ in range(3)))
    assert results == [[], [], []]
    assert logins == 2


async def test_canceled_waiter_keeps_shared_fetch_until_close_and_bypass_is_fresh():
    started = asyncio.Event()
    release = asyncio.Event()
    count = 0

    class Blocked(PlanetFitnessClient):
        async def _fetch_benefit_availability_uncached(self, *args, **kwargs):
            nonlocal count
            count += 1
            if count == 1:
                started.set()
                await release.wait()
            return count

    client = Blocked(_make_session(lambda *_: pytest.fail("unexpected HTTP")))
    fetch = client.async_get_benefit_availability
    args = (DEMO_STUDIO_ID, DEMO_BENEFIT_MEN_ID)
    waiter = asyncio.create_task(fetch(*args))
    await started.wait()
    shared = next(iter(client._inflight_availability.values()))
    try:
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert list(client._inflight_availability.values()) == [shared]
        assert await fetch(*args, bypass_coalesce=True) == 2
        await client.async_close()
        assert shared.cancelled()
        assert not client._inflight_availability
    finally:
        release.set()
        await asyncio.gather(shared, return_exceptions=True)


@pytest.mark.parametrize(
    ("condition","error","attempts"),
    [
        (401, PlanetFitnessAuthError, 1),
        (403, PlanetFitnessPermissionError, 1),
        (429, PlanetFitnessRateLimitError, 1),
        (500, PlanetFitnessTransientError, 3),
        (502, PlanetFitnessTransientError, 3),
        (503, PlanetFitnessTransientError, 3),
        (504, PlanetFitnessTransientError, 3),
        ("dns", PlanetFitnessTransientError, 3),
        ("offline", PlanetFitnessTransientError, 3),
        ("empty", PlanetFitnessUnexpectedResponseError, 1),
        ("malformed", PlanetFitnessUnexpectedResponseError, 1),
        ("unexpected", PlanetFitnessUnexpectedResponseError, 1),
    ],
)
async def test_transport_boundaries(condition, error, attempts):
    sent = 0

    def request(method, url, **kwargs):
        nonlocal sent
        assert method == "GET"
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(body={"tenantName": "demo"})
        sent += 1
        if condition == "dns":
            raise aiohttp.ClientConnectorDNSError(None, OSError())
        if condition == "offline":
            raise TimeoutError
        if isinstance(condition, str):
            return _FakeResponse(raw_text={"empty":"", "malformed":"{", "unexpected":"[]"}[condition])
        return _FakeResponse(condition, headers={"Retry-After":"3600"})

    client = PlanetFitnessClient(_make_session(request))
    with patch.object(client, "_backoff_delay", return_value=0), pytest.raises(error):
        await client.async_get_benefit_availability(DEMO_STUDIO_ID, DEMO_BENEFIT_MEN_ID)
    assert sent == attempts


async def test_coordinator_respects_retry_after_on_manual_refresh(hass):
    entry = _member_entry()
    entry.add_to_hass(hass)
    sent = 0

    def request(method, url, **kwargs):
        nonlocal sent
        sent += 1
        return _FakeResponse(429, headers={"Retry-After": "7200"})

    client = PlanetFitnessClient(_make_session(request))
    cuts = CutsCoordinator(hass,entry,client,ClubCoordinator(hass,entry,client))
    for _ in range(2):
        with pytest.raises(UpdateFailed) as err:
            await cuts._async_update_data()
        assert err.value.retry_after >= 7199
    assert sent == 1

