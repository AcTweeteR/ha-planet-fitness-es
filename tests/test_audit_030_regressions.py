"""Comprehensive regression tests for Release 0.3.0 audit & Codex findings."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.core import Event, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.planet_fitness_es import (
    async_migrate_entry,
    async_remove_entry,
)
from custom_components.planet_fitness_es.api import (
    PlanetFitnessClient,
    PlanetFitnessTransientError,
    _parse_pricing_info,
)
from custom_components.planet_fitness_es.const import (
    ALERT_MODE_BEFORE_NEXT_BOOKING,
    ALERT_MODE_BEST_ONLY,
    ALERT_MODE_NEXT_DAYS,
    ALERT_MODE_PREFERRED,
    AUTH_MODE_MEMBER,
    AUTH_MODE_PUBLIC,
    CONF_ACCOUNT_HASH,
    CONF_ALERT_COOLDOWN_MINUTES,
    CONF_ALERT_GROUP_SLOTS,
    CONF_ALERT_MAX_DAYS,
    CONF_ALERT_MODE,
    CONF_ALLOW_BOOKING_WRITES,
    CONF_AUTH_MODE,
    CONF_BENEFIT_IDS,
    CONF_CUTS_TIME_FROM,
    CONF_CUTS_TIME_TO,
    CONF_CUTS_WEEKDAYS,
    CONF_EMAIL,
    CONF_ENABLE_ATTENDANCE,
    CONF_PASSWORD,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    DOMAIN,
    EVENT_SLOT_AVAILABLE,
    SERVICE_BOOK_APPOINTMENT,
    SERVICE_BOOK_CLASS,
    SERVICE_CANCEL_BOOKING,
    SERVICE_CHECK_AVAILABILITY,
    SERVICE_GET_ATTENDANCE_SUMMARY,
    SERVICE_GET_CLUB_STATUS,
)
from custom_components.planet_fitness_es.models import (
    BookingOutcome,
    BookingStatus,
    CancellationPolicyStatus,
    CancellationRule,
    CostClassification,
    OccupancyLevel,
    PricingInfo,
    UtilizationHour,
    is_pf_cuts_service,
    normalize_text,
    parse_decimal_amount,
    parse_zone,
)
from custom_components.planet_fitness_es.services import _find_matching_booking
from custom_components.planet_fitness_es.trend import (
    OccupancySample,
    compare_to_historic,
    find_best_window,
    prune_samples,
    upcoming_expected_hours,
)

from .conftest import (
    DEMO_BENEFIT_MEN_ID,
    DEMO_BENEFIT_WOMEN_ID,
    DEMO_STUDIO_2_ID,
    DEMO_STUDIO_ID,
    DEMO_STUDIO_NAME,
    build_mock_client,
    make_availability,
    make_booking,
    make_course,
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


def _member_entry(
    *, allow_writes: bool = True, attendance: bool = True, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    opts: dict[str, Any] = {
        CONF_ALLOW_BOOKING_WRITES: allow_writes,
        CONF_ENABLE_ATTENDANCE: attendance,
    }
    if options:
        opts.update(options)
    return MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id=f"member:{DEMO_STUDIO_ID}:abcdef0123456789",
        data={
            CONF_AUTH_MODE: AUTH_MODE_MEMBER,
            CONF_EMAIL: "demo-member@example.com",
            CONF_PASSWORD: "secret-password-030",
            CONF_ACCOUNT_HASH: "abcdef0123456789",
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
        options=opts,
    )


# ------------------------------------------------------------------
# CODEX #1: Unambiguous booking identification
# ------------------------------------------------------------------


def test_find_matching_booking_simultaneous_different_services_and_clubs() -> None:
    """Simultaneous bookings for different services or clubs must never false-match."""
    tz = parse_zone("Europe/Madrid")
    st = datetime(2027, 2, 10, 18, 0, tzinfo=tz)
    en = datetime(2027, 2, 10, 18, 20, tzinfo=tz)

    other_service = make_booking(
        booking_id="bk-yoga",
        title="YOGA",
        item_type="COURSE",
        start=st,
        end=en,
        studio_id=DEMO_STUDIO_ID,
        benefit_id=None,
        course_id=555,
    )
    other_club = make_booking(
        booking_id="bk-other-club",
        title="PF Cuts Hombre",
        item_type="APPOINTMENT",
        start=st,
        end=en,
        studio_id=DEMO_STUDIO_2_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
    )
    exact = make_booking(
        booking_id="bk-exact",
        title="PF Cuts Hombre",
        item_type="APPOINTMENT",
        start=st,
        end=en,
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        resource_ids=(501,),
    )

    # Without exact booking, simultaneous Yoga or other-club booking must NOT match
    res_none = _find_matching_booking(
        [other_service, other_club],
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        item_type="APPOINTMENT",
        title="PF Cuts Hombre",
        start=st,
        end=en,
        resource_ids=(501,),
    )
    assert res_none.status == "none"

    # With exact present alongside simultaneous other bookings, it matches unambiguously
    res_ok = _find_matching_booking(
        [other_service, other_club, exact],
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        item_type="APPOINTMENT",
        title="PF Cuts Hombre",
        start=st,
        end=en,
        resource_ids=(501,),
    )
    assert res_ok.status == "matched"
    assert res_ok.booking is not None and res_ok.booking.booking_id == "bk-exact"

    # Two indistinguishable bookings at the exact same slot -> ambiguous (never confirmed!)
    dup1 = make_booking(
        booking_id="bk-dup-1",
        title="PF Cuts Hombre",
        start=st,
        end=en,
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
    )
    dup2 = make_booking(
        booking_id="bk-dup-2",
        title="PF Cuts Hombre",
        start=st,
        end=en,
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
    )
    res_amb = _find_matching_booking(
        [dup1, dup2],
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        item_type="APPOINTMENT",
        title="PF Cuts Hombre",
        start=st,
        end=en,
    )
    assert res_amb.status == "ambiguous"

    # Timestamp-only booking with no IDs and no title -> ambiguous (insufficient evidence)
    bare = make_booking(
        booking_id="bk-bare",
        title="",
        start=st,
        end=en,
        studio_id=None,
        benefit_id=None,
        course_id=None,
        resource_ids=(),
    )
    res_bare = _find_matching_booking(
        [bare],
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        title="PF Cuts Hombre",
        start=st,
        end=en,
    )
    assert res_bare.status == "ambiguous"


# ------------------------------------------------------------------
# CODEX #2: Unknown cost never coerced to zero + strict Decimal & currency
# ------------------------------------------------------------------


def test_pricing_parser_and_decimal_validation() -> None:
    """Unknown pricing stays UNKNOWN; negative/NaN/Inf amounts are rejected."""
    assert _parse_pricing_info(None).classification == CostClassification.UNKNOWN
    assert _parse_pricing_info({}).classification == CostClassification.UNKNOWN
    assert (
        _parse_pricing_info({"usable": False, "money": None}).classification
        == CostClassification.NOT_AVAILABLE
    )
    assert (
        _parse_pricing_info({"money": {"amount": 10}}).classification
        == CostClassification.UNKNOWN
    )  # missing currency
    assert (
        _parse_pricing_info(
            {
                "state": "MEMBER_ONLY",
                "usable": True,
                "money": None,
                "priceAndTaxInformation": None,
            }
        ).classification
        == CostClassification.UNKNOWN
    )
    assert (
        _parse_pricing_info(
            {
                "state": "MEMBER_ONLY",
                "usable": True,
                "money": {"amount": 0, "currency": "EUR"},
                "consumesContingent": False,
            }
        ).classification
        == CostClassification.INCLUDED_IN_MEMBERSHIP
    )
    paid = _parse_pricing_info({"money": {"amount": "12.50", "currency": "EUR"}})
    assert paid.classification == CostClassification.PAID
    assert paid.amount == Decimal("12.50")
    assert paid.currency == "EUR"

    assert parse_decimal_amount("-1.00") is None
    assert parse_decimal_amount("NaN") is None
    assert parse_decimal_amount("Infinity") is None
    assert parse_decimal_amount(True) is None
    assert parse_decimal_amount("0.00") == Decimal("0.00")


@pytest.mark.asyncio
async def test_book_appointment_blocks_unknown_cost_currency_and_price_drift(
    hass: HomeAssistant,
) -> None:
    """Booking must block unknown pricing, invalid/negative cost, currency mismatch, or price drift."""
    slot = make_slot(hours_from_now=30)
    client = build_mock_client(member_mode=True, slots=(slot,), bookings=[])
    entry = _member_entry()
    entry.add_to_hass(hass)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # 1. Unknown provider pricing -> blocked even with acknowledged_cost=0
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(
                slots=(slot,),
                pricing=PricingInfo(classification=CostClassification.UNKNOWN),
            )
        )
        with pytest.raises(ServiceValidationError, match="unknown"):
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

        # 2. Negative / NaN cost -> blocked
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot,), cost_amount=0.0)
        )
        for bad_cost in (-5.0, "NaN", "inf"):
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
                        "acknowledged_cost": bad_cost,
                        "acknowledged_terms": True,
                        "confirm": True,
                    },
                    blocking=True,
                    return_response=True,
                )

        # 3. Currency mismatch on paid item -> blocked
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot,), cost_amount=10.00)
        )
        with pytest.raises(ServiceValidationError, match="currency"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_BOOK_APPOINTMENT,
                {
                    "club_name": DEMO_STUDIO_NAME,
                    "benefit_id": DEMO_BENEFIT_MEN_ID,
                    "service_name": "PF Cuts Hombre",
                    "start_datetime": slot.raw_start,
                    "end_datetime": slot.raw_end,
                    "acknowledged_cost": 10.0,
                    "acknowledged_currency": "USD",
                    "acknowledged_terms": True,
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        # 4. Price changed right before write (0 -> 15.00 EUR) -> invalidates prior approval
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(slot,), cost_amount=15.00)
        )
        with pytest.raises(ServiceValidationError, match=r"15\.00 EUR"):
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


# ------------------------------------------------------------------
# CODEX #3: Strict fail-closed cancellation policy & comms error safety
# ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "payload", "expected_status", "expected_can_cancel"),
    [
        (404, None, CancellationPolicyStatus.UNKNOWN_POLICY, False),
        (200, {}, CancellationPolicyStatus.UNKNOWN_POLICY, False),
        (200, {"irrelevant": 1}, CancellationPolicyStatus.INCOMPLETE_INFO, False),
        (
            200,
            {"cancelationType": "CANCELATION_NOT_POSSIBLE"},
            CancellationPolicyStatus.FORBIDDEN,
            False,
        ),
        (
            200,
            {
                "cancelationType": "CANCELATION_AFTER_LATEST_NOT_POSSIBLE",
                "afterLastPossibleCancelationDate": True,
            },
            CancellationPolicyStatus.DEADLINE_EXPIRED,
            False,
        ),
        (
            200,
            {
                "cancelationType": "CANCELATION_WITH_FEE",
                "afterLastPossibleCancelationDate": False,
                "penalty": {"amount": "5.00", "currency": "EUR"},
            },
            CancellationPolicyStatus.ALLOWED_WITH_PENALTY,
            True,
        ),
        (
            200,
            {
                "cancelationType": "CANCELATION_AFTER_LATEST_NOT_POSSIBLE",
                "afterLastPossibleCancelationDate": False,
            },
            CancellationPolicyStatus.ALLOWED,
            True,
        ),
        (503, {"error": "down"}, CancellationPolicyStatus.COMMUNICATION_ERROR, False),
    ],
)
async def test_cancellation_rule_fail_closed_matrix(
    status_code: int,
    payload: Any,
    expected_status: CancellationPolicyStatus,
    expected_can_cancel: bool,
) -> None:
    def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        if url.endswith("/login"):
            return _FakeResponse(200, {})
        if "/cancelationruleinfo" in url:
            return _FakeResponse(status_code, payload)
        return _FakeResponse(404)

    client = PlanetFitnessClient(
        _make_session(handler), email="member@example.com", password="pw"
    )
    with patch("asyncio.sleep", new=AsyncMock()):
        rule = await client.async_get_cancellation_rule(9001)
    assert rule.status == expected_status
    assert rule.can_cancel is expected_can_cancel


@pytest.mark.asyncio
async def test_cancel_booking_blocks_unknown_policy_missing_numeric_id_and_comms_error(
    hass: HomeAssistant,
) -> None:
    """Missing numeric_id, unknown policy, unacked penalty, and reconciliation comms errors are handled safely."""
    no_num = make_booking(booking_id="bk-nonum", numeric_id=None)
    normal = make_booking(booking_id="bk-ok", numeric_id=9002)

    client = build_mock_client(member_mode=True, bookings=[no_num, normal])
    entry = _member_entry()
    entry.add_to_hass(hass)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # 1. Missing numeric_id -> blocked
        with pytest.raises(ServiceValidationError, match="numeric_id"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_CANCEL_BOOKING,
                {"booking_id": "bk-nonum", "confirm": True},
                blocking=True,
                return_response=True,
            )

        # 2. Unknown policy -> blocked
        client.async_get_cancellation_rule = AsyncMock(
            return_value=CancellationRule(
                status=CancellationPolicyStatus.UNKNOWN_POLICY, can_cancel=False
            )
        )
        with pytest.raises(ServiceValidationError, match="unknown"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_CANCEL_BOOKING,
                {"booking_id": "bk-ok", "confirm": True},
                blocking=True,
                return_response=True,
            )

        # 3. Penalty policy requires acknowledged_penalty=True
        client.async_get_cancellation_rule = AsyncMock(
            return_value=CancellationRule(
                status=CancellationPolicyStatus.ALLOWED_WITH_PENALTY,
                can_cancel=True,
                has_penalty=True,
            )
        )
        with pytest.raises(ServiceValidationError, match="penalty"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_CANCEL_BOOKING,
                {"booking_id": "bk-ok", "confirm": True},
                blocking=True,
                return_response=True,
            )

        # 4. Post-DELETE communication error -> returns unknown_result (NEVER confirmed!)
        client.async_get_cancellation_rule = AsyncMock(
            return_value=CancellationRule(
                status=CancellationPolicyStatus.ALLOWED, can_cancel=True
            )
        )
        client.async_get_bookings = AsyncMock(
            side_effect=[[normal], PlanetFitnessTransientError("timeout")]
        )
        res = await hass.services.async_call(
            DOMAIN,
            SERVICE_CANCEL_BOOKING,
            {"booking_id": "bk-ok", "confirm": True},
            blocking=True,
            return_response=True,
        )
        assert res["outcome"] == BookingOutcome.UNKNOWN_RESULT.value
        assert res["confirmed"] is False


# ------------------------------------------------------------------
# CODEX #4: Class booking parity & waiting list != confirmed seat
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_book_class_parity_and_waiting_list_never_confirmed(
    hass: HomeAssistant,
) -> None:
    """Class booking enforces full safeguards and never reports waiting list as confirmed."""
    full_course = make_course(
        course_id=300099,
        name="ZUMBA",
        booked_participants=12,
        max_participants=12,
        waiting_list_active=True,
    )
    wl_booking = make_booking(
        booking_id="bk-wl-1",
        numeric_id=888,
        title="ZUMBA",
        item_type="COURSE",
        start=full_course.start,
        end=full_course.end,
        benefit_id=full_course.benefit_id,
        course_id=full_course.course_id,
        status="WAITING_LIST",
        booking_status=BookingStatus.WAITING_LIST,
    )

    client = build_mock_client(member_mode=True, bookings=[])
    client.async_get_courses = AsyncMock(return_value=[full_course])
    entry = _member_entry()
    entry.add_to_hass(hass)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # 1. Full class without waiting_list=True -> rejected
        with pytest.raises(ServiceValidationError, match="full"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_BOOK_CLASS,
                {
                    "club_name": DEMO_STUDIO_NAME,
                    "course_id": 300099,
                    "class_name": "ZUMBA",
                    "start_datetime": full_course.start.isoformat(),
                    "end_datetime": full_course.end.isoformat(),
                    "acknowledged_cost": 0.0,
                    "acknowledged_terms": True,
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        # 2. With waiting_list=True -> returns outcome="waiting_list", confirmed=False!
        client.async_get_bookings = AsyncMock(side_effect=[[], [wl_booking], [wl_booking]])
        res = await hass.services.async_call(
            DOMAIN,
            SERVICE_BOOK_CLASS,
            {
                "club_name": DEMO_STUDIO_NAME,
                "course_id": 300099,
                "class_name": "zumba",
                "start_datetime": full_course.start.isoformat(),
                "end_datetime": full_course.end.isoformat(),
                "acknowledged_cost": 0.0,
                "waiting_list": True,
                "acknowledged_terms": True,
                "confirm": True,
            },
            blocking=True,
            return_response=True,
        )
        assert res["outcome"] == BookingOutcome.WAITING_LIST.value
        assert res["confirmed"] is False
        assert res["waiting_list"] is True


# ------------------------------------------------------------------
# CODEX #5: Case & Unicode insensitive PF Cuts filtering
# ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "cat", "expected"),
    [
        ("PF Cuts Hombre", None, True),
        ("PF CUTS Mujer", None, True),
        ("PF CUTS HOMBRE", None, True),
        ("  pf   cuts   mujer  ", None, True),
        ("PF-Cuts_Estilismo", None, True),
        ("Peluquería Express", None, True),
        ("Corte de pelo", "PF CUTS", True),
        ("Entrenamiento CORE", "CLASSES", False),
    ],
)
def test_pf_cuts_unicode_and_case_normalization(
    name: str, cat: str | None, expected: bool
) -> None:
    assert is_pf_cuts_service(name, cat) is expected
    assert normalize_text("  Córdoba,   España ") == "cordoba, espana"


# ------------------------------------------------------------------
# PHASE 5: Smart Alerts (grouping, cooldown, filter change re-baseline, modes)
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_smart_alerts_grouping_cooldown_filter_rebaseline_and_modes(
    hass: HomeAssistant,
) -> None:
    """Verify anti-spam alert grouping, cooldown, filter change re-baseline, and alert modes."""
    s1 = make_slot(hours_from_now=24)
    s2 = make_slot(hours_from_now=26)
    s3 = make_slot(hours_from_now=28)

    client = build_mock_client(member_mode=True, slots=(s1,), bookings=[])
    entry = _member_entry(
        options={
            CONF_ALERT_MODE: ALERT_MODE_PREFERRED,
            CONF_ALERT_COOLDOWN_MINUTES: 60,
            CONF_ALERT_GROUP_SLOTS: True,
        }
    )
    entry.add_to_hass(hass)

    fired: list[Event] = []
    hass.bus.async_listen(EVENT_SLOT_AVAILABLE, fired.append)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert len(fired) == 0

        # Two new slots appear simultaneously -> grouped into ONE event!
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s1, s2, s3))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 1
        assert fired[0].data["grouped"] is True
        assert fired[0].data["slots_count"] == 2

        # Another new slot appears within 60 min cooldown -> suppressed!
        s4 = make_slot(hours_from_now=30)
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s1, s2, s3, s4))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 1

        # Changing filter options reloads entry and MUST NOT spam fake alerts!
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                CONF_ALERT_COOLDOWN_MINUTES: 0,
                CONF_ALERT_MODE: ALERT_MODE_BEST_ONLY,
                CONF_CUTS_WEEKDAYS: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
            },
        )
        await hass.async_block_till_done()
        assert len(fired) == 1

        # In BEST_ONLY mode, two new slots fire only the earliest one (slots_count=1)
        s5 = make_slot(hours_from_now=32)
        s6 = make_slot(hours_from_now=34)
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s1, s2, s3, s4, s5, s6))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 2
        assert fired[1].data["slots_count"] == 1
        assert fired[1].data["slot_key"] == s5.stable_key


# ------------------------------------------------------------------
# PHASE 6 & 10: HH:MM:SS historic occupancy, closed skip, static cache, year boundary
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_historic_hhmmss_occupancy_closed_skip_and_static_cache() -> None:
    """Historic HH:MM:SS bars parse cleanly; closed clubs skip live calls; static endpoints cached."""
    calls: list[str] = []

    def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        calls.append(url)
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        if url.endswith("/utilization/reveal"):
            return _FakeResponse(200, {"value": True})
        if url.endswith("/utilization/v2/indicator/limits"):
            return _FakeResponse(
                200,
                {
                    "value": {
                        "utilizationIndicatorLowLimitPercentage": 30,
                        "utilizationIndicatorNormalLimitPercentage": 65,
                    }
                },
            )
        if url.endswith("/utilization/v2/historic/week"):
            return _FakeResponse(
                200,
                {
                    "days": {
                        "MONDAY": [
                            {"startTime": "08:00:00", "percentage": 22},
                            {"startTime": "09:00:00", "percentage": 35},
                            {"startTime": "18:00:00", "percentage": 88},
                        ]
                    }
                },
            )
        if url.endswith("/utilization/v2/today"):
            return _FakeResponse(
                200,
                [{"startTime": "18:00:00", "percentage": 92, "current": True}],
            )
        if url.endswith("/utilization/v2/active-checkin"):
            return _FakeResponse(200, {"value": 120})
        return _FakeResponse(404)

    client = PlanetFitnessClient(_make_session(handler))

    # 1. Open poll populates static cache and parses HH:MM:SS historic bars + VERY_HIGH level
    occ1 = await client.async_get_occupancy(100001, club_open=True)
    assert occ1.revealed is True
    assert occ1.level == OccupancyLevel.VERY_HIGH
    assert "MONDAY" in occ1.historic_weekday_hourly
    assert [h.hour for h in occ1.historic_weekday_hourly["MONDAY"]] == [8, 9, 18]

    # 2. Second poll reuses static cache (no repeat reveal/limits/historic calls!)
    before_count = len(calls)
    occ2 = await client.async_get_occupancy(100001, club_open=True)
    assert occ2.current_percentage == 92
    new_urls = calls[before_count:]
    assert not any("reveal" in u or "limits" in u or "historic" in u for u in new_urls)
    assert len(new_urls) == 2  # only today + active-checkin

    # 3. Closed poll emits 0 HTTP calls and returns OccupancyLevel.CLOSED!
    closed_before = len(calls)
    occ_closed = await client.async_get_occupancy(100001, club_open=False)
    assert occ_closed.level == OccupancyLevel.CLOSED
    assert occ_closed.current_percentage is None
    assert len(calls) == closed_before  # ZERO HTTP requests!


def test_trend_best_window_comparison_and_outage_reset() -> None:
    hours = (
        UtilizationHour(hour=8, percentage=20, is_historic=True),
        UtilizationHour(hour=9, percentage=24, is_historic=True),
        UtilizationHour(hour=10, percentage=40, is_historic=True),
        UtilizationHour(hour=18, percentage=80, is_historic=True),
    )
    win = find_best_window(hours, after_hour=8, window_hours=2)
    assert win is not None and win["label"] == "08:00-10:00"
    assert win["average_percentage"] == 22

    cmp = compare_to_historic(60, hours, current_hour=18)
    assert cmp is not None and cmp.status == "quieter_than_usual" and cmp.delta_percentage == -20

    upcoming = upcoming_expected_hours(hours, current_hour=8, limit=2)
    assert len(upcoming) == 2 and all(u["is_estimate"] is True for u in upcoming)

    # Gap > 1h resets stale samples
    pruned = prune_samples(
        [OccupancySample(0.0, 20), OccupancySample(5000.0, 80)],
        now=5000.0,
    )
    assert len(pruned) == 1 and pruned[0].percentage == 80


@pytest.mark.asyncio
async def test_year_boundary_chunking_no_duplicates_or_gaps() -> None:
    """Chunking across Dec 28 -> Jan 10 covers every day with zero overlap or gap."""
    ranges: list[tuple[str, str]] = []

    def handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(200, {"tenantName": "planet-fitness-eu"})
        if "/next-available" in url:
            return _FakeResponse(200, {"bookableItem": None})
        if "/single-appointment-benefit/" in url:
            p = kwargs["params"]
            ranges.append((p["startDate"], p["endDate"]))
            return _FakeResponse(200, {"id": 200001, "name": "PF Cuts", "slots": []})
        return _FakeResponse(404)

    client = PlanetFitnessClient(_make_session(handler))
    await client.async_get_benefit_availability(
        100001, 200001, horizon_days=14, start_day=date(2026, 12, 28)
    )
    assert ranges == [("2026-12-28", "2027-01-03"), ("2027-01-04", "2027-01-10")]


# ------------------------------------------------------------------
# PHASE 8 & 9: Assistant read actions, public->member upgrade, reconfigure error safety, cleanup
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assistant_actions_get_club_status_and_attendance_and_cached_availability(
    hass: HomeAssistant,
) -> None:
    """New Assist/assistant read services return structured zero-HTTP cached data cleanly."""
    slot = make_slot(hours_from_now=12)
    client = build_mock_client(
        member_mode=True, slots=(slot,), bookings=[], occupancy_revealed=True
    )
    entry = _member_entry()
    entry.add_to_hass(hass)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        status = await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_CLUB_STATUS,
            {},
            blocking=True,
            return_response=True,
        )
        assert status["club_name"] == DEMO_STUDIO_NAME
        assert status["occupancy"]["revealed"] is True
        assert status["membership"]["plan_name"] == "PF Demo Plan"

        att = await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_ATTENDANCE_SUMMARY,
            {},
            blocking=True,
            return_response=True,
        )
        assert att["visits_this_week"] == 2
        assert att["days_since_last_visit"] == 1

        # Cached check_availability makes zero extra API calls
        calls_before = client.async_get_benefit_availability.call_count
        cached = await hass.services.async_call(
            DOMAIN,
            SERVICE_CHECK_AVAILABILITY,
            {"use_cached": True, "horizon_days": 14},
            blocking=True,
            return_response=True,
        )
        assert cached["used_cache"] is True
        assert client.async_get_benefit_availability.call_count == calls_before

        # Unload closes isolated client session cleanly
        assert await hass.config_entries.async_unload(entry.entry_id)
        client.async_close.assert_awaited()
        await async_remove_entry(hass, entry)


@pytest.mark.asyncio
async def test_reconfigure_public_to_member_upgrade_and_error_preserves_benefits(
    hass: HomeAssistant,
) -> None:
    """Public -> Member reconfigure upgrades cleanly, and transient errors never wipe benefit_ids."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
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

    mock_client = build_mock_client(member_mode=True)
    # 1. Transient error on async_get_benefits must abort WITHOUT wiping benefit_ids
    mock_client.async_get_benefits = AsyncMock(
        side_effect=PlanetFitnessTransientError("portal busy")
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
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        r2 = await hass.config_entries.flow.async_configure(
            r1["flow_id"], {CONF_AUTH_MODE: AUTH_MODE_PUBLIC, "change_club": False}
        )
        assert r2["type"] is FlowResultType.ABORT
        assert r2["reason"] == "cannot_connect"
        assert entry.data[CONF_BENEFIT_IDS] == [DEMO_BENEFIT_MEN_ID]

        # 2. Public -> Member upgrade succeeds in-place without duplicates
        mock_client.async_get_benefits = AsyncMock(
            return_value=build_mock_client(member_mode=True).async_get_benefits.return_value
        )
        u1 = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        u2 = await hass.config_entries.flow.async_configure(
            u1["flow_id"], {CONF_AUTH_MODE: AUTH_MODE_MEMBER, "change_club": False}
        )
        assert u2["step_id"] == "credentials"
        u3 = await hass.config_entries.flow.async_configure(
            u2["flow_id"],
            {CONF_EMAIL: "demo@example.com", CONF_PASSWORD: "pw"},
        )
        assert u3["step_id"] == "club"
        u4 = await hass.config_entries.flow.async_configure(
            u3["flow_id"], {CONF_STUDIO_ID: str(DEMO_STUDIO_ID)}
        )
        assert u4["step_id"] == "services"
        u5 = await hass.config_entries.flow.async_configure(
            u4["flow_id"],
            {CONF_BENEFIT_IDS: [str(DEMO_BENEFIT_MEN_ID), str(DEMO_BENEFIT_WOMEN_ID)]},
        )
        assert u5["type"] is FlowResultType.ABORT
        assert u5["reason"] == "reconfigure_successful"
        assert entry.data[CONF_AUTH_MODE] == AUTH_MODE_MEMBER
        assert entry.unique_id == f"member:{DEMO_STUDIO_ID}:abcdef0123456789"


@pytest.mark.asyncio
async def test_migration_v2_to_v3_preserves_all_settings(hass: HomeAssistant) -> None:
    """Upgrading a v2 (0.2.0) config entry to v3 (0.3.0) preserves options and sets alert defaults."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=f"member:{DEMO_STUDIO_ID}:abcdef0123456789",
        data={
            CONF_AUTH_MODE: AUTH_MODE_MEMBER,
            CONF_EMAIL: "demo@example.com",
            CONF_PASSWORD: "pw",
            CONF_ACCOUNT_HASH: "abcdef0123456789",
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
        options={
            CONF_CUTS_WEEKDAYS: ["mon", "wed"],
            CONF_CUTS_TIME_FROM: "17:00",
            CONF_CUTS_TIME_TO: "21:00",
            CONF_ALLOW_BOOKING_WRITES: True,
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert entry.version == 4
    assert entry.options[CONF_CUTS_WEEKDAYS] == ["mon", "wed"]
    assert entry.options[CONF_ALLOW_BOOKING_WRITES] is True
    assert entry.options[CONF_ALERT_MODE] == ALERT_MODE_PREFERRED
    assert entry.options[CONF_ALERT_COOLDOWN_MINUTES] == 0
    assert entry.options[CONF_ALERT_MAX_DAYS] == 3
    assert entry.options[CONF_ALERT_GROUP_SLOTS] is True
    # Ensure alert mode constants are importable and tested
    assert ALERT_MODE_BEFORE_NEXT_BOOKING != ALERT_MODE_NEXT_DAYS


@pytest.mark.asyncio
async def test_smart_alerts_before_next_booking_next_days_and_already_booked_exclusion(
    hass: HomeAssistant,
) -> None:
    """Verify before_next_booking, next_days, already-booked exclusion, and trigger_reason."""
    s_early = make_slot(hours_from_now=20)
    s_booked = make_slot(hours_from_now=48)
    s_late = make_slot(hours_from_now=120)

    existing_bk = make_booking(
        booking_id="bk-existing",
        start=s_booked.start,
        end=s_booked.end,
        benefit_id=DEMO_BENEFIT_MEN_ID,
    )
    client = build_mock_client(member_mode=True, slots=(), bookings=[existing_bk])
    entry = _member_entry(
        options={
            CONF_ALERT_MODE: ALERT_MODE_BEFORE_NEXT_BOOKING,
            CONF_ALERT_COOLDOWN_MINUTES: 0,
            CONF_ALERT_GROUP_SLOTS: True,
        }
    )
    entry.add_to_hass(hass)

    fired: list[Event] = []
    hass.bus.async_listen(EVENT_SLOT_AVAILABLE, fired.append)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # s_early (< booking), s_booked (already booked), s_late (> booking) appear
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s_early, s_booked, s_late))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 1
        assert fired[0].data["slots_count"] == 1
        assert fired[0].data["slot_key"] == s_early.stable_key
        assert fired[0].data["alert_mode"] == ALERT_MODE_BEFORE_NEXT_BOOKING

        # Now switch to next_days=2 and verify distant slot is filtered out
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                CONF_ALERT_MODE: ALERT_MODE_NEXT_DAYS,
                CONF_ALERT_MAX_DAYS: 2,
            },
        )
        await hass.async_block_till_done()
        s_day1 = make_slot(hours_from_now=18)
        s_day9 = make_slot(hours_from_now=24 * 9)
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s_early, s_day1, s_day9))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(fired) == 2
        assert fired[1].data["slot_key"] == s_day1.stable_key
        assert fired[1].data["trigger_reason"] == "released_slot"


@pytest.mark.asyncio
async def test_isolated_sessions_offline_close_and_lab_rollback(
    hass: HomeAssistant,
) -> None:
    """Offline startup closes owned session cleanly; multi-account entries get isolated sessions; downgrade safely aborts."""
    # 1. Offline startup fails with ConfigEntryNotReady and closes client session
    offline_client = build_mock_client(member_mode=False)
    offline_client.async_get_studio_detail = AsyncMock(
        side_effect=PlanetFitnessTransientError("no internet")
    )
    e_off = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="club:999999",
        data={
            CONF_AUTH_MODE: AUTH_MODE_PUBLIC,
            CONF_STUDIO_ID: 999999,
            CONF_STUDIO_NAME: "Club Offline",
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
    )
    e_off.add_to_hass(hass)
    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient",
        return_value=offline_client,
    ):
        assert await hass.config_entries.async_setup(e_off.entry_id) is False
        offline_client.async_close.assert_awaited()

    # 2. Verify async_create_clientsession is called with isolated CookieJar per entry
    created_jars: list[Any] = []
    real_create = aiohttp.ClientSession

    def spy_create(hass_obj, **kwargs):
        created_jars.append(kwargs.get("cookie_jar"))
        sess = MagicMock(spec=real_create)
        sess.closed = False
        sess.close = AsyncMock(return_value=None)
        return sess

    c1 = build_mock_client(member_mode=True)
    c2 = build_mock_client(member_mode=True, studio_id=DEMO_STUDIO_2_ID)
    m1 = _member_entry()
    m2 = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id=f"member:{DEMO_STUDIO_2_ID}:9999888877776666",
        data={
            CONF_AUTH_MODE: AUTH_MODE_MEMBER,
            CONF_EMAIL: "second@example.com",
            CONF_PASSWORD: "pw2",
            CONF_ACCOUNT_HASH: "9999888877776666",
            CONF_STUDIO_ID: DEMO_STUDIO_2_ID,
            CONF_STUDIO_NAME: "Club 2",
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [],
        },
    )
    m1.add_to_hass(hass)
    m2.add_to_hass(hass)
    with (
        patch(
            "custom_components.planet_fitness_es.async_create_clientsession",
            side_effect=spy_create,
        ),
        patch(
            "custom_components.planet_fitness_es.PlanetFitnessClient",
            side_effect=[c1, c2],
        ),
    ):
        assert await hass.config_entries.async_setup(m1.entry_id)
        assert await hass.config_entries.async_setup(m2.entry_id)
        await hass.async_block_till_done()
        assert len(created_jars) >= 2
        assert created_jars[0] is not created_jars[1]
        assert isinstance(created_jars[0], aiohttp.CookieJar)

    # 3. Simulated lab rollback: entry migrated to future version must be rejected cleanly
    e_future = MockConfigEntry(domain=DOMAIN, version=99, data={})
    assert await async_migrate_entry(hass, e_future) is False


@pytest.mark.asyncio
async def test_ha_session_async_close_uses_detach_never_close(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Closing a client backed by HA async_create_clientsession must never emit frame warnings."""
    from homeassistant.helpers.aiohttp_client import async_create_clientsession

    # 1. Config-flow style temporary session (auto_cleanup=False, owns_session=True) -> uses detach()
    temp_sess = async_create_clientsession(
        hass, auto_cleanup=False, cookie_jar=aiohttp.CookieJar(unsafe=False)
    )
    client_temp = PlanetFitnessClient(temp_sess, owns_session=True)
    await client_temp.async_close()

    # 2. Entry style session (auto_cleanup=True, owns_session=False) -> clears state without close()
    entry_sess = async_create_clientsession(
        hass, cookie_jar=aiohttp.CookieJar(unsafe=False)
    )
    client_entry = PlanetFitnessClient(entry_sess, owns_session=False)
    await client_entry.async_close()

    assert "closes the Home Assistant aiohttp session" not in caplog.text
