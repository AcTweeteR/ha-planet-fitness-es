"""Source-level regressions for member identity and provider evidence."""

import asyncio
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.planet_fitness_es.api import (
    PlanetFitnessAuthError,
    PlanetFitnessClient,
    _parse_pricing_info,
)
from custom_components.planet_fitness_es.const import DOMAIN
from custom_components.planet_fitness_es.models import (
    BookingStatus,
    CostClassification,
    PricingInfo,
    opaque_hash,
)
from custom_components.planet_fitness_es.reconciliation import (
    validate_acknowledged_price,
)

from .conftest import (
    DEMO_STUDIO_NAME,
    build_mock_client,
    make_availability,
    make_booking,
)
from .test_api import _FakeResponse, _make_session
from .test_autonomous_050 import _member_entry, _slot_at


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


def test_member_only_unpriced_flag_is_strictly_scoped():
    # Live Planet Fitness España PF Cuts payload: MEMBER_ONLY + usable=True + money=None
    live = _parse_pricing_info(
        {"state": "MEMBER_ONLY", "usable": True, "money": None, "priceAndTaxInformation": None}
    )
    assert live.classification == CostClassification.UNKNOWN
    assert live.is_bookable_cost_known is False
    assert live.member_only_unpriced is True

    # Any money object, contingent option, or non-true usable MUST keep member_only_unpriced=False
    for info, opt in [
        ({"state": "MEMBER_ONLY", "usable": True, "money": {"amount": 15, "currency": "EUR"}}, None),
        ({"state": "MEMBER_ONLY", "usable": True, "money": {"amount": 0, "currency": "EUR"}}, None),
        ({"state": "MEMBER_ONLY", "usable": True, "money": None}, "USAGE_REQUIRES_CONTINGENT"),
        ({"state": "MEMBER_ONLY", "usable": True, "money": None}, "UNKNOWN_OPTION"),
        ({"state": "MEMBER_ONLY", "usable": False, "money": None}, None),
        ({"state": "UNKNOWN", "usable": True, "money": None}, None),
    ]:
        parsed = _parse_pricing_info(info, booking_option_type=opt)
        assert parsed.member_only_unpriced is False


async def test_member_only_unpriced_interactive_two_step_and_guards(hass):
    """Real MEMBER_ONLY unpriced payload: 2-step confirmed works, direct without flag & auto_book stay blocked."""
    slot = _slot_at(date.today() + timedelta(days=2), "19:20", "19:40")
    member_pricing = _parse_pricing_info(
        {"state": "MEMBER_ONLY", "usable": True, "money": None, "priceAndTaxInformation": None}
    )
    avail = make_availability(slots=(slot,), pricing=member_pricing)
    fake = build_mock_client(member_mode=True, slots=(slot,), bookings=[])
    fake.async_get_benefit_availability = AsyncMock(return_value=avail)
    fake.async_book_single_appointment = AsyncMock(return_value={"id": 888})

    entry = _member_entry(allow_writes=True, allow_auto=True)
    entry.add_to_hass(hass)
    with (
        patch("custom_components.planet_fitness_es.PlanetFitnessClient", return_value=fake),
        patch("custom_components.planet_fitness_es.services.RECONCILE_READ_DELAY_SECONDS", 0),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # 1. check_availability accepts service_name filter
        checked = await hass.services.async_call(
            DOMAIN,
            "check_availability",
            {"service_name": "pf cuts hombre", "use_cached": True},
            blocking=True,
            return_response=True,
        )
        assert len(checked["services"]) == 1
        assert checked["services"][0]["pricing"]["member_only_unpriced"] is True

        # 2. Direct book_appointment WITHOUT acknowledged_member_terms stays blocked
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                "book_appointment",
                {
                    "club_name": DEMO_STUDIO_NAME,
                    "benefit_id": slot.benefit_id,
                    "service_name": "PF Cuts Hombre",
                    "start_datetime": slot.raw_start,
                    "end_datetime": slot.raw_end,
                    "acknowledged_cost": "0.00",
                    "acknowledged_terms": True,
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )
        fake.async_book_single_appointment.assert_not_called()

        # 3. Unattended AUTO_BOOK stays blocked even when allow_auto_booking=True
        watch = await hass.services.async_call(
            DOMAIN,
            "create_watch",
            {
                "label": "Auto blocked on member_only_unpriced",
                "service_name": "PF Cuts Hombre",
                "end_date": (date.today() + timedelta(days=3)).isoformat(),
                "mode": "auto_book",
                "authorize_auto_book": True,
                "requester_id": "owner_1",
                "chat_id": "chat_1",
            },
            blocking=True,
            return_response=True,
        )
        assert watch["mode"] == "auto_book"
        fake.async_book_single_appointment.assert_not_called()

        # 4. prepare_operation resolves benefit_id from service_name and end_datetime from unique start_datetime
        prep = await hass.services.async_call(
            DOMAIN,
            "prepare_operation",
            {
                "operation_type": "book_appointment",
                "service_name": "PF Cuts Hombre",
                "start_datetime": slot.raw_start,
                "requester_id": "owner_1",
                "chat_id": "chat_1",
            },
            blocking=True,
            return_response=True,
        )
        assert "sin importe indicado en el portal" in prep["summary"]
        assert "0,00" not in prep["summary"]
        assert prep["details"]["acknowledged_member_terms"] is True

        # 5. If provider suddenly adds a price before execution, execute_confirmed_operation MUST abort
        paid_pricing = PricingInfo(
            classification=CostClassification.PAID,
            amount=Decimal("12.00"),
            currency="EUR",
        )
        fake.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot,), pricing=paid_pricing)
        )
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                "execute_confirmed_operation",
                {
                    "confirmation_token": prep["confirmation_token"],
                    "requester_id": "owner_1",
                    "chat_id": "chat_1",
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )
        fake.async_book_single_appointment.assert_not_called()

        # 6. Prepare again under unchanged MEMBER_ONLY unpriced terms and confirm -> succeeds & reconciles
        fake.async_get_benefit_availability = AsyncMock(return_value=avail)
        prep2 = await hass.services.async_call(
            DOMAIN,
            "prepare_operation",
            {
                "operation_type": "book_appointment",
                "service_name": "PF Cuts Hombre",
                "start_datetime": slot.raw_start,
                "requester_id": "owner_1",
                "chat_id": "chat_1",
            },
            blocking=True,
            return_response=True,
        )
        booked = make_booking(
            booking_id="888",
            numeric_id=888,
            start=slot.start,
            end=slot.end,
            resource_ids=slot.resource_ids,
        )

        async def _book_then_appear(**kwargs):
            fake.async_get_bookings = AsyncMock(return_value=[booked])
            return {"id": 888}

        fake.async_book_single_appointment = AsyncMock(side_effect=_book_then_appear)
        exec_res = await hass.services.async_call(
            DOMAIN,
            "execute_confirmed_operation",
            {
                "confirmation_token": prep2["confirmation_token"],
                "requester_id": "owner_1",
                "chat_id": "chat_1",
                "confirm": True,
            },
            blocking=True,
            return_response=True,
        )
        assert exec_res["confirmed"] is True
        assert exec_res["outcome"] == "confirmed"
        assert exec_res["pricing"]["amount"] is None
        assert fake.async_book_single_appointment.await_count == 1


async def test_member_only_unpriced_interactive_watch_selection(hass):
    """notify_and_select displays honest disclaimer and books when the owner explicitly picks option 1."""
    slot = _slot_at(date.today() + timedelta(days=2), "19:20", "19:40")
    member_pricing = _parse_pricing_info(
        {"state": "MEMBER_ONLY", "usable": True, "money": None, "priceAndTaxInformation": None}
    )
    avail = make_availability(slots=(slot,), pricing=member_pricing)
    fake = build_mock_client(member_mode=True, slots=(slot,), bookings=[])
    fake.async_get_benefit_availability = AsyncMock(return_value=avail)
    booked = make_booking(
        booking_id="889",
        numeric_id=889,
        start=slot.start,
        end=slot.end,
        resource_ids=slot.resource_ids,
    )

    async def _book_then_appear(**kwargs):
        fake.async_get_bookings = AsyncMock(return_value=[booked])
        return {"id": 889}

    fake.async_book_single_appointment = AsyncMock(side_effect=_book_then_appear)
    entry = _member_entry(allow_writes=True, allow_auto=False)
    entry.add_to_hass(hass)
    with (
        patch("custom_components.planet_fitness_es.PlanetFitnessClient", return_value=fake),
        patch("custom_components.planet_fitness_es.services.RECONCILE_READ_DELAY_SECONDS", 0),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        watch = await hass.services.async_call(
            DOMAIN,
            "create_watch",
            {
                "label": "Interactive member_only",
                "service_name": "PF Cuts Hombre",
                "end_date": (date.today() + timedelta(days=3)).isoformat(),
                "mode": "notify_and_select",
                "requester_id": "owner_1",
                "chat_id": "chat_1",
            },
            blocking=True,
            return_response=True,
        )
        # Force an evaluation cycle so the watch opens a selection context
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()

        reply = await hass.services.async_call(
            DOMAIN,
            "handle_reply",
            {
                "text": "1",
                "requester_id": "owner_1",
                "chat_id": "chat_1",
                "message_id": "msg_sel_member_only",
            },
            blocking=True,
            return_response=True,
        )
        assert reply["handled"] is True
        assert reply["executed"] is True
        assert reply["watch_id"] == watch["watch_id"]
        assert fake.async_book_single_appointment.await_count == 1
