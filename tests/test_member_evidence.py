"""Source-level regressions for member identity and provider evidence."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.planet_fitness_es.api import (
    PlanetFitnessAuthError,
    PlanetFitnessClient,
    _parse_pricing_info,
)
from custom_components.planet_fitness_es.models import (
    BookingStatus,
    CostClassification,
    opaque_hash,
)
from custom_components.planet_fitness_es.reconciliation import (
    validate_acknowledged_price,
)

from .test_api import _FakeResponse, _make_session


@pytest.mark.parametrize(
    ("terms", "option"),
    [
        ({}, None),
        ({"money": None, "priceAndTaxInformation": None}, None),
        ({"money": None}, "USAGE_REQUIRES_CONTINGENT"),
        ({"money": {"amount": 0, "currency": "EUR"}}, None),
        ({"money": {"amount": 0, "currency": "EUR"}}, "UNKNOWN_OPTION"),
        (
            {"money": {"amount": 0, "currency": "EUR"}, "usable": "true"},
            "USAGE_REQUIRES_CONTINGENT",
        ),
        (
            {"money": {"amount": 0, "currency": "EUR"}, "consumesContingent": False},
            "USAGE_REQUIRES_CONTINGENT",
        ),
    ],
)
def test_member_only_does_not_prove_cost_or_unlimited_use(terms, option):
    parsed = _parse_pricing_info(
        {"state": "MEMBER_ONLY", "usable": True, **terms},
        booking_option_type=option,
    )
    assert parsed.classification == CostClassification.UNKNOWN
    assert parsed.amount is None
    assert not parsed.is_bookable_cost_known
    with pytest.raises(ServiceValidationError):
        validate_acknowledged_price("0", "EUR", parsed, acknowledged_contingent=True)


@pytest.mark.parametrize("consumes", [True, False])
def test_explicit_member_terms(consumes):
    info = {
        "money": {"amount": "0.00", "currency": "EUR"},
        "state": "MEMBER_ONLY",
        "usable": True,
        "consumesContingent": consumes,
    }
    pricing = _parse_pricing_info(info)
    assert pricing.consumes_contingent is consumes
    if consumes:
        with pytest.raises(ServiceValidationError):
            validate_acknowledged_price("0", "EUR", pricing)
    assert validate_acknowledged_price(
        "0", "EUR", pricing, acknowledged_contingent=consumes
    ) == (0, "EUR")


_BOUND_MEMBER = opaque_hash("demo:uid:13")


def _member_client(identity, calls, *, account_hash=_BOUND_MEMBER):
    def respond(method, url, **kwargs):
        calls.append(url.rsplit("/", 1)[-1])
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(body={"tenantName": "demo"})
        if url.endswith("/login"):
            return _FakeResponse(body={})
        if url.endswith("/v1/me/info"):
            return _FakeResponse(body=identity)
        return _FakeResponse(body=[])

    return PlanetFitnessClient(
        _make_session(respond),
        email="user@example.com",
        password="demo",
        expected_account_hash=account_hash,
    )


@pytest.mark.parametrize(
    "identity", [{"id": 14}, {}, {"id": True}, {"id": []}, {"id": 0}, {"id": ""}]
)
async def test_mismatch_blocks_writes_and_reconciliation(identity):
    calls = []
    client = _member_client(identity, calls)
    with pytest.raises(PlanetFitnessAuthError):
        await client.async_get_bookings_detailed()
    with pytest.raises(PlanetFitnessAuthError):
        await client.async_book_course(course_appointment_id=123)
    with pytest.raises(PlanetFitnessAuthError):
        await client.async_cancel_booking("booking")
    assert set(calls) <= {"web", "login", "info"}


async def test_absent_binding_blocks_mutation():
    calls = []
    client = _member_client({"id": 13}, calls, account_hash="")
    with pytest.raises(PlanetFitnessAuthError):
        await client.async_book_course(course_appointment_id=123)
    assert "bookcourse" not in calls


async def test_identity_verification_is_shared_and_invalidated_by_login():
    calls = []
    identity = {"id": 13}
    client = _member_client(identity, calls)
    await asyncio.gather(*(client.async_get_bookings_detailed() for _ in range(3)))
    assert calls.count("info") == 1
    assert calls.count("current") == 3
    identity["id"] = 42
    await client.async_login(force=True)
    with pytest.raises(PlanetFitnessAuthError):
        await client.async_get_bookings_detailed()
    assert calls.count("info") == 2
    assert calls.count("current") == 3


def _record():
    return {
        "id": 41,
        "itemType": "APPOINTMENT",
        "title": "Synthetic",
        "studio": {"id": 8},
        "benefitId": 10,
        "status": "BOOKED",
        "startDateTime": "2030-01-03T11:00:00Z",
        "endDateTime": "2030-01-03T11:20:00Z",
    }


@pytest.mark.parametrize(
    "change",
    [
        {"itemType": None},
        {"itemType": ""},
        {"id": True},
        {"id": -4},
        {"id": {}},
        {"studio": {"id": True}},
        {"studioId": 15},
        {"calendarItemId": 123},
        {"benefit": {"id": 20}},
        {"employees": [{}]},
        {"customerStatus": False},
        {"resourceIds": [""]},
        {"endDateTime": "2030-01-03T10:20:00Z"},
    ],
)
async def test_incomplete_or_contradictory_booking_is_not_valid_evidence(change):
    client = PlanetFitnessClient(_make_session(None))
    client._request_json = AsyncMock(return_value=[{**_record(), **change}])
    result = await client.async_get_bookings_detailed()
    assert not result.complete
    assert result.bookings == ()


async def test_booking_with_explicit_resource_ids():
    client = PlanetFitnessClient(_make_session(None))
    client._request_json = AsyncMock(
        return_value=[{**_record(), "resourceIds": [6, 8]}]
    )
    result = await client.async_get_bookings_detailed()
    assert result.complete
    assert result.bookings[0].resource_ids == (6, 8)
    assert result.bookings[0].booking_status == BookingStatus.BOOKED


@pytest.mark.parametrize(
    "change",
    [
        {"bookable": "false"},
        {"bookable": None},
        {"bookable": False},
        {"alreadyBooked": True},
        {"onWaitingList": True},
        {"benefitId": 9},
        {"studio": {"id": 11}},
        {"employees": [{}]},
        {"endDateTime": "2030-01-03T10:20:00Z"},
    ],
)
def test_ambiguous_or_unbookable_slots_are_not_candidates(change):
    slots = PlanetFitnessClient._parse_slots(
        [{**_record(), "bookable": True, **change}], 8, 10, "Europe/Madrid"
    )
    assert not any(s.bookable for s in slots)


@pytest.mark.parametrize(
    "change",
    [
        {"bookable": "false"},
        {"bookable": None},
        {"alreadyBooked": True},
        {"onWaitingList": True},
        {"studio": {"id": 13}},
        {"benefitId": 20},
        {"endDateTime": "2030-01-03T10:20:00Z"},
    ],
)
async def test_class_requires_explicit_matching_availability(change):
    client = PlanetFitnessClient(_make_session(None))
    slot = {**_record(), "bookable": True, **change}
    client._request_json = AsyncMock(
        return_value=[
            {
                "id": 41,
                "benefitId": 10,
                "name": "Synthetic",
                "slots": [slot],
                "waitingListActive": "false",
            }
        ]
    )
    courses = await client.async_get_courses(8)
    assert not any(c.bookable or c.waiting_list_active for c in courses)


@pytest.mark.parametrize(
    "disagreement",
    [
        {"bookingId": 42},
        {"bookingId": -4},
        {"uuid": " "},
        {"uuid": "../invalid"},
        {"uuid": False},
        {"id": "0"},
        {"id": "not-an-id"},
    ],
)
async def test_conflicting_or_unsafe_identifiers_are_incomplete(disagreement):
    client = PlanetFitnessClient(_make_session(None))
    client._request_json = AsyncMock(return_value=[{**_record(), **disagreement}])
    result = await client.async_get_bookings_detailed()
    assert not result.complete
    assert result.bookings == ()


async def test_opaque_member_identity_matches_original_hash_algorithm():
    calls = []
    client = _member_client(
        {"id": "member-01"},
        calls,
        account_hash=opaque_hash("demo:uid:member-01"),
    )
    assert (await client.async_get_bookings_detailed()).complete
    assert calls.count("info") == 1


async def test_missing_bookable_is_listed_for_information_only():
    client = PlanetFitnessClient(_make_session(None))
    record = {
        **_record(),
        "startDateTime": "2090-01-03T11:00:00Z",
        "endDateTime": "2090-01-03T11:20:00Z",
    }
    client._request_json = AsyncMock(
        return_value={
            "name": "Synthetic",
            "id": 10,
            "slots": [record],
            "bookingInfo": {"state": "MEMBER_ONLY", "usable": True},
        }
    )
    available = await client.async_get_benefit_availability(8, 10, horizon_days=1)
    assert len(available.slots) == 1
    assert available.slots[0].bookable is False
    assert not available.pricing.is_bookable_cost_known
