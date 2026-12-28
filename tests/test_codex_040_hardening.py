"""Comprehensive regression tests for Release 0.4.0 (Codex Phases 2-5, 6, 8, 9, 11)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.planet_fitness_es.api import (
    PlanetFitnessClient,
    _parse_pricing_info,
)
from custom_components.planet_fitness_es.const import (
    ALERT_MODE_PREFERRED,
    AUTH_MODE_MEMBER,
    CONF_ACCOUNT_HASH,
    CONF_ALERT_COOLDOWN_MINUTES,
    CONF_ALERT_GROUP_SLOTS,
    CONF_ALERT_MODE,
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
    EVENT_WATCH_MATCHED,
    SERVICE_BOOK_APPOINTMENT,
    SERVICE_CANCEL_BOOKING,
    SERVICE_CANCEL_WATCH,
    SERVICE_CHECK_AVAILABILITY,
    SERVICE_CREATE_WATCH,
    SERVICE_EXECUTE_CONFIRMED_OPERATION,
    SERVICE_LIST_WATCHES,
    SERVICE_PREPARE_OPERATION,
)
from custom_components.planet_fitness_es.hours import build_club_hours
from custom_components.planet_fitness_es.models import (
    BookingOutcome,
    BookingStatus,
    CancellationPolicyStatus,
    CancellationRule,
    CostClassification,
    OpeningHourEntry,
    PricingInfo,
    parse_currency,
    parse_decimal_amount,
    parse_zone,
)
from custom_components.planet_fitness_es.services import (
    _find_matching_booking,
    _outcome_from_booking,
)

from .conftest import (
    DEMO_BENEFIT_MEN_ID,
    DEMO_STUDIO_ID,
    DEMO_STUDIO_NAME,
    build_mock_client,
    make_availability,
    make_booking,
    make_slot,
)


class _FakeResponse:
    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.status = status
        self._body = body
        self.headers: dict[str, str] = {}
        self.cookies: dict[str, Any] = {}
        self.content_length = 10

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def text(self) -> str:
        return "" if self._body is None else json.dumps(self._body)

    async def json(self, content_type: str | None = None) -> Any:
        return self._body


def _make_session(handler) -> MagicMock:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.closed = False
    session.close = AsyncMock(return_value=None)
    session.request = MagicMock(side_effect=handler)
    session.post = MagicMock(side_effect=lambda url, **kw: handler("POST", url, **kw))
    return session


def _member_entry(options: dict[str, Any] | None = None) -> MockConfigEntry:
    opts: dict[str, Any] = {
        CONF_ALLOW_BOOKING_WRITES: True,
        CONF_ENABLE_ATTENDANCE: True,
    }
    if options:
        opts.update(options)
    return MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id=f"member:{DEMO_STUDIO_ID}:fedcba9876543210",
        data={
            CONF_AUTH_MODE: AUTH_MODE_MEMBER,
            CONF_EMAIL: "demo-040@example.com",
            CONF_PASSWORD: "secret-password-040",
            CONF_ACCOUNT_HASH: "fedcba9876543210",
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
        options=opts,
    )


# ------------------------------------------------------------------
# FASE 2: Strict allowlist fail-closed cancellation policy (all 4 Codex cases + more)
# ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_status", "expected_can_cancel", "expected_penalty"),
    [
        # Codex Case 1
        ({}, CancellationPolicyStatus.UNKNOWN_POLICY, False, False),
        # Codex Case 2: unknown new rule MUST NOT default to allowed
        (
            {"cancelationType": "UNKNOWN_NEW_RULE"},
            CancellationPolicyStatus.UNKNOWN_POLICY,
            False,
            False,
        ),
        # Codex Case 3: fee policy without exact penalty amount/currency MUST block
        (
            {
                "cancelationType": "CANCELATION_WITH_FEE",
                "afterLastPossibleCancelationDate": False,
            },
            CancellationPolicyStatus.INCOMPLETE_INFO,
            False,
            True,
        ),
        # Codex Case 4: missing cancelationType MUST block even if afterLast=False
        (
            {"afterLastPossibleCancelationDate": False},
            CancellationPolicyStatus.INCOMPLETE_INFO,
            False,
            False,
        ),
        # Penalty with unknown currency MUST block
        (
            {
                "cancelationType": "CANCELATION_WITH_FEE",
                "afterLastPossibleCancelationDate": False,
                "penalty": {"amount": "5.00"},
            },
            CancellationPolicyStatus.INCOMPLETE_INFO,
            False,
            True,
        ),
        # Penalty with exact amount & valid currency -> ALLOWED_WITH_PENALTY
        (
            {
                "cancelationType": "CANCELATION_WITH_FEE",
                "afterLastPossibleCancelationDate": False,
                "penalty": {"amount": "7.50", "currency": "EUR"},
            },
            CancellationPolicyStatus.ALLOWED_WITH_PENALTY,
            True,
            True,
        ),
        # Expired wall-clock lastPossibleCancelationDate -> DEADLINE_EXPIRED
        (
            {
                "cancelationType": "FREE_CANCELATION",
                "afterLastPossibleCancelationDate": False,
                "lastPossibleCancelationDate": "2020-01-01T10:00:00.000+01:00[Europe/Madrid]",
            },
            CancellationPolicyStatus.DEADLINE_EXPIRED,
            False,
            False,
        ),
        # Explicit allowlisted free cancellation before deadline -> ALLOWED
        (
            {
                "cancelationType": "CANCELATION_AFTER_LATEST_NOT_POSSIBLE",
                "afterLastPossibleCancelationDate": False,
            },
            CancellationPolicyStatus.ALLOWED,
            True,
            False,
        ),
    ],
)
async def test_codex_phase2_cancellation_allowlist_matrix(
    payload: dict[str, Any],
    expected_status: CancellationPolicyStatus,
    expected_can_cancel: bool,
    expected_penalty: bool,
) -> None:
    def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        if url.endswith("/login"):
            return _FakeResponse(200, {})
        return _FakeResponse(200, payload)

    client = PlanetFitnessClient(
        _make_session(handler), email="member@example.com", password="pw"
    )
    rule = await client.async_get_cancellation_rule(9001)
    assert rule.status == expected_status
    assert rule.can_cancel is expected_can_cancel
    assert rule.has_penalty is expected_penalty


@pytest.mark.asyncio
async def test_cancel_booking_requires_exact_penalty_amount_currency_and_guards_truncation(
    hass: HomeAssistant,
) -> None:
    """Penalty cancellation requires exact amount+currency; truncated list never confirms cancel."""
    bk = make_booking(booking_id="bk-pen", numeric_id=505)
    client = build_mock_client(member_mode=True, bookings=[bk])
    client.last_bookings_truncated = False
    entry = _member_entry()
    entry.add_to_hass(hass)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        client.async_get_cancellation_rule = AsyncMock(
            return_value=CancellationRule(
                status=CancellationPolicyStatus.ALLOWED_WITH_PENALTY,
                can_cancel=True,
                has_penalty=True,
                penalty_amount=Decimal("5.00"),
                penalty_currency="EUR",
            )
        )

        # Wrong penalty amount -> blocked
        with pytest.raises(ServiceValidationError, match="Penalty mismatch"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_CANCEL_BOOKING,
                {
                    "booking_id": "bk-pen",
                    "acknowledged_penalty": True,
                    "acknowledged_penalty_amount": "2.00",
                    "acknowledged_penalty_currency": "EUR",
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        # Exact penalty amount+currency, but truncated post-DELETE list -> UNKNOWN_RESULT (not confirmed!)
        client.async_get_bookings = AsyncMock(side_effect=[[bk], [], []])
        client.last_bookings_truncated = True
        res = await hass.services.async_call(
            DOMAIN,
            SERVICE_CANCEL_BOOKING,
            {
                "booking_id": "bk-pen",
                "acknowledged_penalty": True,
                "acknowledged_penalty_amount": "5.00",
                "acknowledged_penalty_currency": "EUR",
                "confirm": True,
            },
            blocking=True,
            return_response=True,
        )
        assert res["outcome"] == BookingOutcome.UNKNOWN_RESULT.value
        assert res["confirmed"] is False
        assert res["reason"] == "partial_bookings_list"


# ------------------------------------------------------------------
# FASE 3: Contradictory IDs, missing booking status -> UNKNOWN, eventual consistency
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_phase3_missing_status_defaults_to_unknown_and_contradictory_id_never_confirms() -> (
    None
):
    """Missing status in API payload stays UNKNOWN; provider_id=999 vs found_id=12 is contradictory."""
    tz = parse_zone("Europe/Madrid")
    st = datetime(2027, 2, 10, 18, 0, tzinfo=tz)
    en = datetime(2027, 2, 10, 18, 20, tzinfo=tz)

    def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        if url.endswith("/login"):
            return _FakeResponse(200, {})
        if "/calendaritems/current" in url:
            return _FakeResponse(
                200,
                [
                    {
                        "id": 12,
                        "title": "PF Cuts Hombre",
                        "itemType": "APPOINTMENT",
                        "startDateTime": st.isoformat(),
                        "endDateTime": en.isoformat(),
                        "studio": {"id": DEMO_STUDIO_ID, "name": DEMO_STUDIO_NAME},
                        "benefitId": DEMO_BENEFIT_MEN_ID,
                        # Intentionally NO status / customerStatus field!
                    }
                ],
            )
        return _FakeResponse(404)

    client = PlanetFitnessClient(
        _make_session(handler), email="member@example.com", password="pw"
    )
    bookings = await client.async_get_bookings()
    assert len(bookings) == 1
    assert bookings[0].booking_status == BookingStatus.UNKNOWN
    assert _outcome_from_booking(bookings[0]) == (BookingOutcome.UNKNOWN_RESULT, False)

    # Provider returned ID 999, but Mis reservas only has ID 12 at same slot -> CONTRADICTORY!
    match = _find_matching_booking(
        bookings,
        booking_id="999",
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        item_type="APPOINTMENT",
        title="PF Cuts Hombre",
        start=st,
        end=en,
    )
    assert match.status == "contradictory"
    assert match.booking is None


@pytest.mark.asyncio
async def test_phase3_eventual_consistency_and_concurrent_duplicate_protection(
    hass: HomeAssistant,
) -> None:
    """Eventual consistency retries read-only GET (never POST); concurrent requests don't double-book."""
    slot = make_slot(hours_from_now=40)
    bk = make_booking(
        booking_id="bk-ec-1",
        numeric_id=701,
        title="PF Cuts Hombre",
        start=slot.start,
        end=slot.end,
    )
    client = build_mock_client(member_mode=True, slots=(slot,), bookings=[])
    client.last_bookings_truncated = False
    entry = _member_entry()
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.planet_fitness_es.PlanetFitnessClient",
            return_value=client,
        ),
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # First GET after POST returns [], second read-only GET returns [bk] -> confirmed, POST called ONCE!
        client.async_book_single_appointment = AsyncMock(return_value={"id": 701})
        client.async_get_bookings = AsyncMock(
            side_effect=[
                [],  # pre-check call 1
                [],  # post-check attempt 1 (eventual consistency delay)
                [bk],  # post-check attempt 2 -> found!
                [bk],  # coordinator refresh
                [bk],  # pre-check call 2 -> already exists!
            ]
        )
        payload = {
            "club_name": DEMO_STUDIO_NAME,
            "benefit_id": DEMO_BENEFIT_MEN_ID,
            "service_name": "PF Cuts Hombre",
            "start_datetime": slot.raw_start,
            "end_datetime": slot.raw_end,
            "acknowledged_cost": "0.00",
            "acknowledged_terms": True,
            "confirm": True,
        }
        r1, r2 = await asyncio.gather(
            hass.services.async_call(
                DOMAIN, SERVICE_BOOK_APPOINTMENT, payload, blocking=True, return_response=True
            ),
            hass.services.async_call(
                DOMAIN, SERVICE_BOOK_APPOINTMENT, payload, blocking=True, return_response=True
            ),
        )
        assert client.async_book_single_appointment.call_count == 1
        outcomes = {r1["outcome"], r2["outcome"]}
        assert outcomes == {
            BookingOutcome.CONFIRMED.value,
            BookingOutcome.ALREADY_EXISTS.value,
        }


# ------------------------------------------------------------------
# FASE 4: Strict pricing parser (all 3 Codex cases, Decimal precision, currency, contingent)
# ------------------------------------------------------------------


def test_codex_phase4_strict_pricing_and_no_lossy_rounding() -> None:
    """Usable=True without explicit state is UNKNOWN; currencies are never defaulted; no rounding."""
    # Codex Cases 1, 2, 3
    assert _parse_pricing_info({}).classification == CostClassification.UNKNOWN
    assert (
        _parse_pricing_info({"usable": True}).classification
        == CostClassification.UNKNOWN
    )
    assert (
        _parse_pricing_info({"usable": True, "state": "UNKNOWN"}).classification
        == CostClassification.UNKNOWN
    )

    # Membership and contingent evidence do not imply a known monetary cost.
    missing_price = _parse_pricing_info(
        {
            "state": "MEMBER_ONLY",
            "money": None,
            "priceAndTaxInformation": None,
            "usable": True,
        },
        booking_option_type="USAGE_REQUIRES_CONTINGENT",
    )
    assert missing_price.classification == CostClassification.UNKNOWN
    assert missing_price.amount is None
    assert missing_price.consumes_contingent is True
    assert missing_price.is_bookable_cost_known is False
    live_pf = _parse_pricing_info(
        {
            "state": "MEMBER_ONLY",
            "money": {"amount": "0.00", "currency": "EUR"},
            "usable": True,
        },
        booking_option_type="USAGE_REQUIRES_CONTINGENT",
    )
    assert live_pf.classification == CostClassification.INCLUDED_IN_MEMBERSHIP
    assert live_pf.amount == Decimal("0.00")
    assert live_pf.consumes_contingent is True
    assert live_pf.is_bookable_cost_known is True

    # Contingent-only without MEMBER_ONLY -> CONTINGENT_REQUIRED (not assumed free!)
    cont = _parse_pricing_info(None, booking_option_type="USAGE_REQUIRES_CONTINGENT")
    assert cont.classification == CostClassification.CONTINGENT_REQUIRED
    assert cont.is_bookable_cost_known is False

    # Unsupported currency & missing currency -> UNKNOWN (no EUR default!)
    assert parse_currency("XXX") is None
    assert parse_currency("EUR") == "EUR"
    assert (
        _parse_pricing_info({"money": {"amount": "10.00"}}).classification
        == CostClassification.UNKNOWN
    )
    assert (
        _parse_pricing_info(
            {"money": {"amount": "10.00", "currency": "XXX"}}
        ).classification
        == CostClassification.UNKNOWN
    )

    # No lossy rounding: 10.004 stays 10.004 != 10.00
    exact = parse_decimal_amount("10.004")
    assert exact == Decimal("10.004")
    assert exact != Decimal("10.00")

    # Tax-inclusive grossPrice takes precedence over net money
    taxed = _parse_pricing_info(
        {
            "money": {"amount": "10.00", "currency": "EUR"},
            "priceAndTaxInformation": {"grossPrice": "12.10", "currency": "EUR"},
        }
    )
    assert taxed.classification == CostClassification.PAID
    assert taxed.amount == Decimal("12.10")
    assert taxed.tax_included is True


# ------------------------------------------------------------------
# FASE 5: Lossless cooldown notification queue (simulated clock + reload!)
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_phase5_cooldown_queues_and_delivers_better_slot_across_reload(
    hass: HomeAssistant,
) -> None:
    """10:00 slot A notifies -> 10:05 better slot B queued during cooldown -> survives reload -> 10:31 notifies B!"""
    base_utc = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    current_clock = [base_utc]

    def fake_utcnow() -> datetime:
        return current_clock[0]

    def fake_now(tz=None) -> datetime:
        return current_clock[0].astimezone(tz or parse_zone("Europe/Madrid"))

    slot_a = make_slot(hours_from_now=24 * 5)
    slot_b = make_slot(hours_from_now=24 * 3)  # earlier/better slot!
    slot_vanished = make_slot(hours_from_now=24 * 4)

    client = build_mock_client(member_mode=False, slots=())
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id=f"club:{DEMO_STUDIO_ID}",
        data={
            CONF_AUTH_MODE: "public",
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
        options={
            CONF_ALERT_MODE: ALERT_MODE_PREFERRED,
            CONF_ALERT_COOLDOWN_MINUTES: 30,
            CONF_ALERT_GROUP_SLOTS: True,
        },
    )
    entry.add_to_hass(hass)

    fired: list[Event] = []
    hass.bus.async_listen(EVENT_SLOT_AVAILABLE, fired.append)

    with (
        patch(
            "custom_components.planet_fitness_es.PlanetFitnessClient",
            return_value=client,
        ),
        patch(
            "custom_components.planet_fitness_es.coordinator.dt_util.utcnow",
            side_effect=fake_utcnow,
        ),
        patch(
            "custom_components.planet_fitness_es.coordinator.dt_util.now",
            side_effect=fake_now,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert len(fired) == 0

        # 10:00: slot_a appears -> notified immediately
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot_a,))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 1
        assert fired[0].data["slot_key"] == slot_a.stable_key

        # 10:05 (cooldown active): slot_b and slot_vanished appear -> held in pending, NOT lost!
        current_clock[0] = base_utc + timedelta(minutes=5)
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot_b, slot_vanished, slot_a))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 1
        assert entry.runtime_data.cuts.pending_notification_count == 2

        # 10:15: reload entry (simulating HA restart during cooldown) -> pending state survives!
        current_clock[0] = base_utc + timedelta(minutes=15)
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot_b, slot_a))  # slot_vanished gone!
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert len(fired) == 1
        assert entry.runtime_data.cuts.pending_notification_count == 1

        # 10:31 (cooldown elapsed!): slot_b is delivered with delayed_by_cooldown=True; vanished slot is skipped!
        current_clock[0] = base_utc + timedelta(minutes=31)
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 2
        assert fired[1].data["slot_key"] == slot_b.stable_key
        assert fired[1].data["slots_count"] == 1
        assert fired[1].data["delayed_by_cooldown"] is True
        assert entry.runtime_data.cuts.pending_notification_count == 0


# ------------------------------------------------------------------
# FASE 8 & 9: Observed today bars, special holiday hours, enhanced check_availability
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase8_observed_today_bars_and_special_holiday_hours() -> None:
    """Future placeholder bars in /today are marked observed=False; holiday hours detected."""
    # Special New Year's Eve schedule: Mon-Wed 06:00-24:00, Thu 06:00-15:00, Fri closed
    hours = build_club_hours(
        (
            OpeningHourEntry("MONDAY", "WEDNESDAY", "06:00:00", "00:00:00"),
            OpeningHourEntry("THURSDAY", "THURSDAY", "06:00:00", "15:00:00"),
            OpeningHourEntry("SATURDAY", "SUNDAY", "08:00:00", "20:00:00"),
        )
    )
    assert hours.special_hours_info(date(2026, 12, 28))["is_special"] is False  # Mon
    thu_info = hours.special_hours_info(date(2026, 12, 31))  # Thu NYE
    assert thu_info["is_special"] is True
    assert thu_info["reason"] == "reduced_or_special_hours"
    fri_info = hours.special_hours_info(date(2027, 1, 1))  # Fri New Year
    assert fri_info["is_special"] is True
    assert fri_info["reason"] == "closed_weekday"

    def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        if url.endswith("/utilization/reveal"):
            return _FakeResponse(200, {"value": True})
        if url.endswith("/utilization/v2/indicator/limits"):
            return _FakeResponse(
                200,
                {
                    "value": {
                        "utilizationIndicatorLowLimitPercentage": 38,
                        "utilizationIndicatorNormalLimitPercentage": 72,
                    }
                },
            )
        if url.endswith("/utilization/v2/historic/week"):
            return _FakeResponse(200, {"days": {}})
        if url.endswith("/utilization/v2/today"):
            return _FakeResponse(
                200,
                [
                    {"startTime": "2026-12-28T07:00:00+01:00[Europe/Madrid]", "percentage": 9, "current": False},
                    {"startTime": "2026-12-28T08:00:00+01:00[Europe/Madrid]", "percentage": 11, "current": True},
                    {"startTime": "2026-12-28T09:00:00+01:00[Europe/Madrid]", "percentage": 5, "current": False},
                ],
            )
        if url.endswith("/utilization/v2/active-checkin"):
            return _FakeResponse(200, {"value": None})
        return _FakeResponse(404)

    occ = await PlanetFitnessClient(_make_session(handler)).async_get_occupancy(
        DEMO_STUDIO_ID, club_open=True
    )
    observed_hours = [h.hour for h in occ.today_hourly if h.observed]
    unobserved_hours = [h.hour for h in occ.today_hourly if not h.observed]
    assert observed_hours == [7, 8]
    assert unobserved_hours == [9]


# ------------------------------------------------------------------
# FASE 11 & 10: Single-use requester/chat confirmation tokens & temporary watches
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase11_confirmation_tokens_and_temporary_watches(
    hass: HomeAssistant,
) -> None:
    """Confirmations enforce requester/chat binding, single-use, price drift; watches match & cancel."""
    slot1 = make_slot(hours_from_now=24)
    slot2 = make_slot(hours_from_now=24)
    # Consecutive slot right after slot1
    slot_next = make_slot(hours_from_now=24)
    from dataclasses import replace

    slot_next = replace(
        slot_next,
        start=slot1.end,
        end=slot1.end + timedelta(minutes=20),
        raw_start=f"{slot1.end.isoformat()}[Europe/Madrid]",
        raw_end=f"{(slot1.end + timedelta(minutes=20)).isoformat()}[Europe/Madrid]",
    )
    bk = make_booking(
        booking_id="bk-tok-1",
        numeric_id=808,
        title="PF Cuts Hombre",
        start=slot1.start,
        end=slot1.end,
    )

    client = build_mock_client(member_mode=True, slots=(slot1, slot_next), bookings=[])
    client.last_bookings_truncated = False
    entry = _member_entry()
    entry.add_to_hass(hass)

    watch_events: list[Event] = []
    hass.bus.async_listen(EVENT_WATCH_MATCHED, watch_events.append)

    with (
        patch(
            "custom_components.planet_fitness_es.PlanetFitnessClient",
            return_value=client,
        ),
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # 1. check_availability supports group_consecutive + last_slot_of_first_day
        av = await hass.services.async_call(
            DOMAIN,
            SERVICE_CHECK_AVAILABILITY,
            {"group_consecutive": True, "use_cached": True},
            blocking=True,
            return_response=True,
        )
        assert len(av["services"][0]["consecutive_ranges"]) == 1
        assert av["services"][0]["consecutive_ranges"][0]["slots_count"] == 2

        # 2. Prepare confirmation token bound to requester='owner' & chat='casa_ai'
        prep = await hass.services.async_call(
            DOMAIN,
            SERVICE_PREPARE_OPERATION,
            {
                "operation_type": "book_appointment",
                "requester_id": "owner",
                "chat_id": "casa_ai",
                "benefit_id": DEMO_BENEFIT_MEN_ID,
                "start_datetime": slot1.raw_start,
                "end_datetime": slot1.raw_end,
            },
            blocking=True,
            return_response=True,
        )
        token = prep["confirmation_token"]

        # Wrong requester MUST be rejected
        with pytest.raises(ServiceValidationError, match="requester_mismatch"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_EXECUTE_CONFIRMED_OPERATION,
                {
                    "confirmation_token": token,
                    "requester_id": "other_member",
                    "chat_id": "casa_ai",
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        # Wrong chat MUST be rejected
        with pytest.raises(ServiceValidationError, match="chat_mismatch"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_EXECUTE_CONFIRMED_OPERATION,
                {
                    "confirmation_token": token,
                    "requester_id": "owner",
                    "chat_id": "wrong_chat",
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        # Valid requester & chat succeeds once
        client.async_book_single_appointment = AsyncMock(return_value={"id": 808})
        client.async_get_bookings = AsyncMock(side_effect=[[], [bk], [bk]])
        exec_ok = await hass.services.async_call(
            DOMAIN,
            SERVICE_EXECUTE_CONFIRMED_OPERATION,
            {
                "confirmation_token": token,
                "requester_id": "owner",
                "chat_id": "casa_ai",
                "confirm": True,
            },
            blocking=True,
            return_response=True,
        )
        assert exec_ok["outcome"] == BookingOutcome.CONFIRMED.value
        assert exec_ok["confirmed"] is True

        # Replay of same token MUST be rejected (single-use!)
        with pytest.raises(ServiceValidationError, match="token_already_used"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_EXECUTE_CONFIRMED_OPERATION,
                {
                    "confirmation_token": token,
                    "requester_id": "owner",
                    "chat_id": "casa_ai",
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        # Price drift between prepare and execute invalidates token!
        prep2 = await hass.services.async_call(
            DOMAIN,
            SERVICE_PREPARE_OPERATION,
            {
                "operation_type": "book_appointment",
                "requester_id": "owner",
                "chat_id": "casa_ai",
                "benefit_id": DEMO_BENEFIT_MEN_ID,
                "start_datetime": slot2.raw_start,
                "end_datetime": slot2.raw_end,
            },
            blocking=True,
            return_response=True,
        )
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(
                slots=(slot2,),
                pricing=PricingInfo(
                    classification=CostClassification.PAID,
                    amount=Decimal("9.99"),
                    currency="EUR",
                ),
            )
        )
        with pytest.raises(ServiceValidationError, match=r"9\.99 EUR"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_EXECUTE_CONFIRMED_OPERATION,
                {
                    "confirmation_token": prep2["confirmation_token"],
                    "requester_id": "owner",
                    "chat_id": "casa_ai",
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        # 3. Temporary availability watch: create, fire deduplicated match, list, cancel
        w = await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "Corte antes del viernes",
                "benefit_id": DEMO_BENEFIT_MEN_ID,
                "end_date": (slot1.start.date() + timedelta(days=3)).isoformat(),
                "requester_id": "owner",
                "chat_id": "casa_ai",
            },
            blocking=True,
            return_response=True,
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(watch_events) == 1
        assert watch_events[0].data["watch_id"] == w["watch_id"]

        # Second refresh with same slot must NOT duplicate watch event
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(watch_events) == 1

        listed = await hass.services.async_call(
            DOMAIN, SERVICE_LIST_WATCHES, {}, blocking=True, return_response=True
        )
        assert listed["watches_count"] == 1

        canceled = await hass.services.async_call(
            DOMAIN,
            SERVICE_CANCEL_WATCH,
            {"watch_id": w["watch_id"]},
            blocking=True,
            return_response=True,
        )
        assert canceled["canceled"] is True


@pytest.mark.asyncio
async def test_adversarial_audit_edge_cases() -> None:
    """Verify adversarial audit findings: contingent+0, conflicting penalties, malformed deadlines, conflicting status."""
    # 1. state=CONTINGENT with money=0 stays CONTINGENT_REQUIRED (not FREE)
    cont_zero = _parse_pricing_info(
        {"usable": True, "state": "CONTINGENT", "money": {"amount": "0.00", "currency": "EUR"}}
    )
    assert cont_zero.classification == CostClassification.CONTINGENT_REQUIRED
    assert cont_zero.consumes_contingent is True

    # 2. Conflicting penalty fields & malformed deadline flags fail closed as INCOMPLETE_INFO
    for bad_payload in (
        {
            "cancelationType": "CANCELATION_WITH_FEE",
            "afterLastPossibleCancelationDate": False,
            "penalty": {"amount": "2.00", "currency": "EUR"},
            "cancelationFee": {"amount": "15.00", "currency": "EUR"},
        },
        {
            "cancelationType": "FREE_CANCELATION",
            "afterLastPossibleCancelationDate": "true",
        },
        {
            "cancelationType": "FREE_CANCELATION",
            "afterLastPossibleCancelationDate": False,
            "lastPossibleCancelationDate": "not-a-date",
        },
    ):
        def mk_h(p):
            def h(m, u, **kw):
                if u.endswith("/whitelabelconfigs/web"):
                    return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
                if u.endswith("/login"):
                    return _FakeResponse(200, {})
                return _FakeResponse(200, p)
            return h

        client = PlanetFitnessClient(_make_session(mk_h(bad_payload)), email="a@b.c", password="p")
        rule = await client.async_get_cancellation_rule(1)
        assert rule.status == CancellationPolicyStatus.INCOMPLETE_INFO
        assert rule.can_cancel is False

    # 3. Exact ID match with contradictory title/service returns contradictory
    tz = parse_zone("Europe/Madrid")
    st = datetime(2027, 3, 1, 10, 0, tzinfo=tz)
    en = st + timedelta(minutes=20)
    bk = make_booking(booking_id="bk-777", numeric_id=777, title="YOGA", start=st, end=en)
    m = _find_matching_booking([bk], booking_id="bk-777", title="PF Cuts Hombre", start=st, end=en)
    assert m.status == "contradictory"
