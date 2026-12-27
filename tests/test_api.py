"""Tests for the isolated async PlanetFitnessClient HTTP layer."""

from __future__ import annotations

import json
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.planet_fitness_es.api import (
    PlanetFitnessAuthError,
    PlanetFitnessClient,
    PlanetFitnessError,
    PlanetFitnessPermissionError,
    PlanetFitnessRateLimitError,
    PlanetFitnessTransientError,
    PlanetFitnessUnexpectedResponseError,
)
from custom_components.planet_fitness_es.models import (
    ClosingPeriod,
    OccupancyLevel,
    OpeningHourEntry,
    SlotAvailabilityStatus,
    StudioDetail,
)


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        body: Any = None,
        headers: dict[str, str] | None = None,
        raw_text: str | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._raw_text = raw_text
        self.headers = headers or {}
        self.cookies: dict[str, Any] = {}
        self.content_length = len(raw_text) if raw_text is not None else 10

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def text(self) -> str:
        if self._raw_text is not None:
            return self._raw_text
        if self._body is None:
            return ""
        return json.dumps(self._body)

    async def json(self, content_type: str | None = None) -> Any:
        if self._raw_text is not None:
            return json.loads(self._raw_text)
        return self._body


def _make_session(handler):
    session = MagicMock(spec=aiohttp.ClientSession)
    session.request = MagicMock(side_effect=handler)
    session.post = MagicMock(side_effect=lambda url, **kw: handler("POST", url, **kw))
    return session


def test_refuses_non_official_base_url() -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    with pytest.raises(PlanetFitnessError):
        PlanetFitnessClient(session, base_url="https://www.mysports.com")
    with pytest.raises(PlanetFitnessError):
        PlanetFitnessClient(session, base_url="http://miembro.planetfitness.es")


@pytest.mark.asyncio
async def test_whitelabel_discovery_and_chunked_pf_cuts() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        params = kwargs.get("params")
        headers = kwargs.get("headers") or {}
        assert "User-Agent" in headers
        assert "HomeAssistant/" not in headers["User-Agent"]
        calls.append((method, url, params))
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(
                200,
                {
                    "tenantName": "planet-fitness-eu",
                    "publicFacilityGroup": "DEMO-GROUP",
                },
            )
        if "/next-available" in url:
            return _FakeResponse(200, {"date": "2027-01-01", "bookableItem": None})
        if "/single-appointment-benefit/200001" in url:
            # Return a slot on the second chunk only
            slots = []
            if params and params["startDate"] == "2027-01-08":
                slots = [
                    {
                        "startDateTime": "2027-01-09T10:00:00.000+01:00[Europe/Madrid]",
                        "endDateTime": "2027-01-09T10:20:00.000+01:00[Europe/Madrid]",
                        "bookable": True,
                        "alreadyBooked": False,
                        "employees": [{"id": 77, "displayedName": "Alex"}],
                        "locations": [],
                        "studio": {"id": 100001, "name": "Club Demo", "zoneId": "Europe/Madrid"},
                    }
                ]
            return _FakeResponse(
                200,
                {
                    "id": 200001,
                    "name": "PF Cuts Hombre",
                    "duration": 20,
                    "slots": slots,
                    "bookingInfo": {"usable": True, "money": None},
                },
            )
        return _FakeResponse(404)

    client = PlanetFitnessClient(_make_session(handler))
    avail = await client.async_get_benefit_availability(
        100001, 200001, horizon_days=14, start_day=date(2027, 1, 1)
    )

    assert avail.status == SlotAvailabilityStatus.AVAILABLE
    assert len(avail.slots) == 1
    assert avail.slots[0].resource_ids == (77,)
    # Verify 14 days was split into two <=7-day chunks
    slot_calls = [c for c in calls if "/single-appointment-benefit/200001" in c[1]]
    assert len(slot_calls) == 2
    assert slot_calls[0][2]["startDate"] == "2027-01-01"
    assert slot_calls[0][2]["endDate"] == "2027-01-07"
    assert slot_calls[1][2]["startDate"] == "2027-01-08"
    assert slot_calls[1][2]["endDate"] == "2027-01-14"


@pytest.mark.asyncio
async def test_availability_classification_states() -> None:
    def make_client(usable: bool, next_item: Any) -> PlanetFitnessClient:
        def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
            if url.endswith("/whitelabelconfigs/web"):
                return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
            if "/next-available" in url:
                return _FakeResponse(200, {"date": "2027-01-01", "bookableItem": next_item})
            return _FakeResponse(
                200,
                {
                    "id": 200001,
                    "name": "PF Cuts Hombre",
                    "duration": 20,
                    "slots": [],
                    "bookingInfo": {"usable": usable},
                },
            )

        return PlanetFitnessClient(_make_session(handler))

    # 1. Service not included in membership
    a1 = await make_client(usable=False, next_item=None).async_get_benefit_availability(
        100001, 200001, horizon_days=3, start_day=date(2027, 1, 1)
    )
    assert a1.status == SlotAvailabilityStatus.SERVICE_NOT_INCLUDED

    # 2. Agenda not published (empty + next-available bookableItem=None)
    a2 = await make_client(usable=True, next_item=None).async_get_benefit_availability(
        100001, 200001, horizon_days=3, start_day=date(2027, 1, 1)
    )
    assert a2.status == SlotAvailabilityStatus.AGENDA_NOT_PUBLISHED

    # 3. No slots in window, but future schedule exists
    a3 = await make_client(
        usable=True,
        next_item={"id": 200001, "slots": []},
    ).async_get_benefit_availability(
        100001, 200001, horizon_days=3, start_day=date(2027, 1, 1)
    )
    assert a3.status == SlotAvailabilityStatus.NO_SLOTS

    # 4. Club closed across queried window
    closed_detail = StudioDetail(
        studio_id=100001,
        name="Club Demo",
        opening_hours=(OpeningHourEntry("MONDAY", "SUNDAY", "06:00:00", "22:00:00"),),
        closing_periods=(ClosingPeriod(date(2027, 1, 1), date(2027, 1, 3)),),
    )
    a4 = await make_client(usable=True, next_item=None).async_get_benefit_availability(
        100001, 200001, horizon_days=3, start_day=date(2027, 1, 1), studio_detail=closed_detail
    )
    assert a4.status == SlotAvailabilityStatus.CLUB_CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "exc_type", "headers"),
    [
        (401, PlanetFitnessAuthError, {}),
        (403, PlanetFitnessPermissionError, {}),
        (429, PlanetFitnessRateLimitError, {"Retry-After": "45"}),
        (503, PlanetFitnessTransientError, {}),
    ],
)
async def test_http_error_taxonomy(
    status: int, exc_type: type[Exception], headers: dict[str, str]
) -> None:
    def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        return _FakeResponse(status, {"error": "fail"}, headers=headers)

    client = PlanetFitnessClient(_make_session(handler))
    with patch("asyncio.sleep", new=AsyncMock()), pytest.raises(exc_type) as err:
        await client.async_get_studios()
    if exc_type is PlanetFitnessRateLimitError:
        assert err.value.retry_after == 45.0


@pytest.mark.asyncio
async def test_disconnect_and_malformed_json() -> None:
    def bad_json(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        return _FakeResponse(200, raw_text="{broken-json")

    client = PlanetFitnessClient(_make_session(bad_json))
    with pytest.raises(PlanetFitnessUnexpectedResponseError):
        await client.async_get_studios()

    def disconnect(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        raise aiohttp.ClientConnectionError("network down")

    client2 = PlanetFitnessClient(_make_session(disconnect))
    with patch("asyncio.sleep", new=AsyncMock()), pytest.raises(PlanetFitnessTransientError):
        await client2.async_get_studios()


@pytest.mark.asyncio
async def test_writes_are_never_retried() -> None:
    post_attempts = 0

    def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        nonlocal post_attempts
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        if url.endswith("/login"):
            return _FakeResponse(200, {})
        if url.endswith("/nox/v1/calendar/booksingle"):
            post_attempts += 1
            return _FakeResponse(503, {"error": "timeout"})
        return _FakeResponse(200, {})

    client = PlanetFitnessClient(
        _make_session(handler), email="member@example.com", password="secret"
    )
    with pytest.raises(PlanetFitnessTransientError):
        await client.async_book_single_appointment(
            studio_id=100001,
            benefit_id=200001,
            start_datetime="2027-01-09T10:00:00.000+01:00[Europe/Madrid]",
            end_datetime="2027-01-09T10:20:00.000+01:00[Europe/Madrid]",
            resource_ids=[77],
        )
    assert post_attempts == 1


@pytest.mark.asyncio
async def test_occupancy_revealed_vs_hidden() -> None:
    def hidden_handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        if url.endswith("/utilization/reveal"):
            return _FakeResponse(200, {"value": False})
        return _FakeResponse(404)

    occ_hidden = await PlanetFitnessClient(_make_session(hidden_handler)).async_get_occupancy(100001)
    assert occ_hidden.revealed is False
    assert occ_hidden.current_percentage is None
    assert occ_hidden.level == OccupancyLevel.NOT_PUBLISHED

    def shown_handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        if url.endswith("/utilization/reveal"):
            return _FakeResponse(200, {"value": True})
        if url.endswith("/utilization/v2/today"):
            return _FakeResponse(
                200,
                [
                    {"startTime": "2027-01-09T10:00:00+01:00[Europe/Madrid]", "percentage": 75, "current": True}
                ],
            )
        if url.endswith("/utilization/v2/active-checkin"):
            return _FakeResponse(200, {"value": 88})
        if url.endswith("/utilization/v2/indicator/limits"):
            return _FakeResponse(
                200,
                {"value": {"utilizationIndicatorLowLimitPercentage": 30, "utilizationIndicatorNormalLimitPercentage": 65}},
            )
        if url.endswith("/utilization/v2/historic/week"):
            return _FakeResponse(
                200,
                {"days": {"SATURDAY": [{"hour": 10, "percentage": 50}]}},
            )
        return _FakeResponse(404)

    occ_shown = await PlanetFitnessClient(_make_session(shown_handler)).async_get_occupancy(100001)
    assert occ_shown.revealed is True
    assert occ_shown.current_percentage == 75
    assert occ_shown.level == OccupancyLevel.HIGH
    assert occ_shown.active_checkins == 88
    assert "SATURDAY" in occ_shown.historic_weekday_hourly
