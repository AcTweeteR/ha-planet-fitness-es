"""Adversarial provider and economic tests using synthetic data and mocked transport."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import aiohttp
import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.planet_fitness_es.api import (
    PlanetFitnessClient,
    PlanetFitnessError,
    _parse_pricing_info,
)
from custom_components.planet_fitness_es.models import (
    BookingStatus,
    parse_booking_status,
)
from custom_components.planet_fitness_es.services import (
    _find_matching_booking,
    _validate_acknowledged_price,
)

from .conftest import make_booking
from .test_api import _FakeResponse, _make_session


def _booking():
    start = datetime(2031, 1, 2, 15, 40, tzinfo=UTC)
    return make_booking(start=start, end=start + timedelta(minutes=20))


@pytest.mark.parametrize(
    "change",
    [
        {"resource_ids": ()},
        {"resource_ids": (501, 502)},
        {"resource_ids": (502,)},
        {"item_type": ""},
        {"studio_id": None},
        {"benefit_id": None},
        {"course_id": 13},
    ],
)
def test_b19_exact_id_never_overrides_incomplete_or_contradictory_evidence(change):
    booked = _booking()
    match = _find_matching_booking(
        [replace(booked, **change)],
        booking_id=booked.booking_id,
        studio_id=booked.studio_id,
        benefit_id=booked.benefit_id,
        item_type=booked.item_type,
        start=booked.start,
        end=booked.end,
        resource_ids=booked.resource_ids,
    )
    assert match.booking is None
    assert match.status in {"ambiguous", "contradictory"}


@pytest.mark.parametrize("raw", ["ACTIVE", "CHECKED_IN", "ATTENDED", "CONFIRMING"])
def test_b10_unverified_alias_never_confirms(raw):
    assert parse_booking_status(raw) != BookingStatus.BOOKED


@pytest.mark.parametrize(
    "info",
    [
        {"usable": True, "state": "CONTINGENT"},
        {"usable": True, "money": {"amount": 0, "currency": "EUR"}},
        {"usable": True, "state": "FREE", "money": {"amount": 0, "grossPrice": "?", "currency": "EUR"}},
        {"usable": True, "state": "FREE", "money": {"amount": 0, "currency": "EUR", "currencyCode": "USD"}},
        {"usable": True, "state": "FREE", "requiresContingent": "false"},
        {"usable": True, "state": "INCLUDED"},
        {"usable": True, "state": "UNKNOWN", "money": {"amount": 0, "currency": "EUR"}},
    ],
)
def test_c18_incomplete_amount_or_conditions_never_authorize_zero(info):
    parsed = _parse_pricing_info(info)
    with pytest.raises(ServiceValidationError):
        _validate_acknowledged_price("0", "EUR", parsed, acknowledged_contingent=True)


@pytest.mark.parametrize("method", ["DELETE", "POST"])
async def test_b08_redirect_and_transport_replay_are_blocked(method):
    attempts = []

    def handler(verb, url, **kwargs):
        attempts.append(kwargs)
        return _FakeResponse(307, {"id": 1})

    client = PlanetFitnessClient(_make_session(handler))
    with pytest.raises(PlanetFitnessError):
        await client._request_json(method, "/synthetic", include_tenant_headers=False)
    assert len(attempts) == 1
    assert attempts[0]["allow_redirects"] is False
    (guard,) = attempts[0]["middlewares"]
    sender = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await guard(None, sender)
    with pytest.raises(PlanetFitnessError):
        await guard(None, sender)
    assert sender.await_count == 1


async def test_b19_contradictory_status_is_never_complete():
    client = PlanetFitnessClient(_make_session(None))
    client._request_json = AsyncMock(return_value=[{
        "id": 42, "status": "BOOKED", "customerStatus": "CANCELED",
        "itemType": "APPOINTMENT", "startDateTime": "2032-01-03T11:00:00Z",
        "endDateTime": "2032-01-03T11:20:00Z",
    }])
    result = await client.async_get_bookings_detailed()
    assert not result.complete
    assert result.contains_id("42")
