"""Comprehensive 0.5.0 regression, E2E (Tests A-N), zero-AI proof, and scaling suite."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.planet_fitness_es import async_migrate_entry
from custom_components.planet_fitness_es.api import (
    PlanetFitnessClient,
    PlanetFitnessTransientError,
    _parse_pricing_info,
)
from custom_components.planet_fitness_es.const import (
    ADAPTIVE_POLL_FAR_MINUTES,
    ADAPTIVE_POLL_IDLE_MINUTES,
    ADAPTIVE_POLL_MID_MINUTES,
    ADAPTIVE_POLL_NEAR_MINUTES,
    AUTH_MODE_MEMBER,
    CONF_ACCOUNT_HASH,
    CONF_ADAPTIVE_POLLING,
    CONF_ALLOW_AUTO_BOOKING,
    CONF_ALLOW_BOOKING_WRITES,
    CONF_ALLOW_CONTINGENT_BOOKING,
    CONF_AUTH_MODE,
    CONF_BENEFIT_IDS,
    CONF_EMAIL,
    CONF_ENABLE_ALERTS,
    CONF_PASSWORD,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    DOMAIN,
    EVENT_WATCH_ACTION_REQUIRED,
    EVENT_WATCH_BOOKED,
    EVENT_WATCH_EXPIRED,
    EVENT_WATCH_MATCHED,
    EVENT_WATCH_UNKNOWN_RESULT,
    SERVICE_AUTHORIZE_AUTO_BOOKING,
    SERVICE_CANCEL_ALL_WATCHES,
    SERVICE_CANCEL_BOOKING,
    SERVICE_CANCEL_WATCH,
    SERVICE_CREATE_WATCH,
    SERVICE_GET_WATCH,
    SERVICE_GET_WATCH_HISTORY,
    SERVICE_GET_WATCH_MATCHES,
    SERVICE_HANDLE_REPLY,
    SERVICE_LIST_WATCHES,
    SERVICE_PAUSE_WATCH,
    SERVICE_PREPARE_OPERATION,
    SERVICE_RESUME_WATCH,
    SERVICE_REVOKE_AUTO_BOOKING,
    SERVICE_UPDATE_WATCH,
)
from custom_components.planet_fitness_es.models import (
    SLOT_MATCH_MODE_FULL,
    SLOT_MATCH_MODE_START_ONLY,
    AppointmentSlot,
    BookingOutcome,
    BookingsFetchResult,
    CancellationPolicyStatus,
    CancellationRule,
    CostClassification,
    CourseSession,
    PricingInfo,
    SelectionPreference,
    SlotFilter,
    WatchMode,
    WatchStatus,
)
from custom_components.planet_fitness_es.reply_parser import parse_user_reply
from custom_components.planet_fitness_es.services import _validate_acknowledged_price
from custom_components.planet_fitness_es.watches import (
    WatchManager,
    compute_watch_expiry,
)

from .conftest import (
    DEMO_BENEFIT_MEN_ID,
    DEMO_STUDIO_ID,
    DEMO_STUDIO_NAME,
    build_mock_client,
    make_availability,
    make_booking,
)

TZ_MADRID = ZoneInfo("Europe/Madrid")
TZ_CANARY = ZoneInfo("Atlantic/Canary")


def _member_entry(
    *,
    allow_writes: bool = True,
    allow_auto: bool = False,
    allow_contingent: bool = False,
    adaptive: bool = True,
    extra_options: dict[str, Any] | None = None,
) -> MockConfigEntry:
    opts: dict[str, Any] = {
        CONF_ALLOW_BOOKING_WRITES: allow_writes,
        CONF_ALLOW_AUTO_BOOKING: allow_auto,
        CONF_ALLOW_CONTINGENT_BOOKING: allow_contingent,
        CONF_ADAPTIVE_POLLING: adaptive,
        CONF_ENABLE_ALERTS: True,
        **(extra_options or {}),
    }
    return MockConfigEntry(
        domain=DOMAIN,
        version=4,
        unique_id=f"member:{DEMO_STUDIO_ID}:0123456789abcdef",
        title=f"{DEMO_STUDIO_NAME} (Socio)",
        data={
            CONF_AUTH_MODE: AUTH_MODE_MEMBER,
            CONF_EMAIL: "demo@example.com",
            CONF_PASSWORD: "secret",
            CONF_ACCOUNT_HASH: "0123456789abcdef",
            CONF_STUDIO_ID: DEMO_STUDIO_ID,
            CONF_STUDIO_NAME: DEMO_STUDIO_NAME,
            CONF_STUDIO_TIMEZONE: "Europe/Madrid",
            CONF_BENEFIT_IDS: [DEMO_BENEFIT_MEN_ID],
        },
        options=opts,
    )


def _slot_at(
    day: date, start_hm: str, end_hm: str, *, tz: ZoneInfo = TZ_MADRID
) -> AppointmentSlot:
    sh, sm = map(int, start_hm.split(":"))
    eh, em = map(int, end_hm.split(":"))
    st = datetime(day.year, day.month, day.day, sh, sm, tzinfo=tz)
    en = datetime(day.year, day.month, day.day, eh, em, tzinfo=tz)
    if en <= st:
        en += timedelta(days=1)
    return AppointmentSlot(
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start=st,
        end=en,
        raw_start=st.isoformat(),
        raw_end=en.isoformat(),
        resource_ids=(101,),
    )


# ======================================================================
# PHASE 1 (P0): FALSE CONFIRMED CANCELLATION ON INCOMPLETE BOOKING RECORD
# ======================================================================


@pytest.mark.asyncio
async def test_phase1_incomplete_booking_record_never_confirms_cancellation(
    hass: HomeAssistant,
) -> None:
    """Reproduces Codex Phase 1 P0: cancel errors + missing endDateTime must return unknown_result."""
    # 1. Verify PlanetFitnessClient.async_get_bookings_detailed preserves raw IDs & flags skipped
    class IncompleteBookingsClient(PlanetFitnessClient):
        def __init__(self) -> None:
            self.last_bookings_truncated = False

        async def _request_json(self, *args: Any, **kwargs: Any) -> Any:
            return [
                {
                    "id": 12,
                    "title": "PF Cuts Hombre",
                    "startDateTime": "2026-12-30T16:40:00+01:00",
                    # endDateTime intentionally missing!
                    "status": "BOOKED",
                }
            ]

    real_client = IncompleteBookingsClient()
    detailed = await real_client.async_get_bookings_detailed(zone_id="Europe/Madrid")
    assert detailed.bookings == ()
    assert detailed.skipped_records == 1
    assert detailed.complete is False
    assert detailed.contains_id("12", 12) is True

    # 2. Verify full _do_cancel_booking flow returns unknown_result (confirmed=False)
    bk = make_booking(booking_id="12", numeric_id=12)
    client = build_mock_client(member_mode=True, bookings=[bk])
    client.async_get_cancellation_rule = AsyncMock(
        return_value=CancellationRule(
            status=CancellationPolicyStatus.ALLOWED, can_cancel=True
        )
    )
    client.async_cancel_booking = AsyncMock(
        side_effect=PlanetFitnessTransientError("502 Bad Gateway")
    )
    client.async_get_bookings_detailed = AsyncMock(
        return_value=BookingsFetchResult(
            bookings=(),
            raw_booking_ids=frozenset({"12"}),
            raw_numeric_ids=frozenset({12}),
            skipped_records=1,
            truncated=False,
        )
    )
    entry = _member_entry(allow_writes=True, allow_contingent=True)
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.planet_fitness_es.PlanetFitnessClient",
            return_value=client,
        ),
        patch("custom_components.planet_fitness_es.services.RECONCILE_READ_DELAY_SECONDS", 0),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        res = await hass.services.async_call(
            DOMAIN,
            SERVICE_CANCEL_BOOKING,
            {"booking_id": "12", "confirm": True},
            blocking=True,
            return_response=True,
        )
        assert res["outcome"] == BookingOutcome.UNKNOWN_RESULT.value
        assert res["confirmed"] is False
        assert res["reason"] == "incomplete_booking_record_still_present"
        # Must NEVER retry the cancel write!
        assert client.async_cancel_booking.await_count == 1


# ======================================================================
# PHASE 2 (P1): CONTINGENT / VOUCHER CONSUMPTION SEPARATED FROM 0.00 COST
# ======================================================================


def test_phase2_contingent_required_even_when_monetary_cost_is_zero() -> None:
    """Reproduces Codex Phase 2 P1 Cases 1, 2, 3: consumes_contingent always requires confirmation."""
    # Case 1: state=CONTINGENT + money=0.00
    p1 = _parse_pricing_info(
        {"usable": True, "state": "CONTINGENT", "money": {"amount": "0.00", "currency": "EUR"}}
    )
    assert p1.classification == CostClassification.CONTINGENT_REQUIRED
    assert p1.consumes_contingent is True
    with pytest.raises(ServiceValidationError, match="contingent"):
        _validate_acknowledged_price("0.00", "EUR", p1, acknowledged_contingent=False)
    assert _validate_acknowledged_price("0.00", "EUR", p1, acknowledged_contingent=True) == (
        Decimal("0.00"),
        "EUR",
    )

    # Case 2: booking_option_type=USAGE_REQUIRES_CONTINGENT + money=0.00 EUR
    p2 = _parse_pricing_info(
        {"usable": True, "money": {"amount": "0.00", "currency": "EUR"}},
        booking_option_type="USAGE_REQUIRES_CONTINGENT",
    )
    assert p2.classification == CostClassification.CONTINGENT_REQUIRED
    assert p2.consumes_contingent is True
    with pytest.raises(ServiceValidationError, match="contingent"):
        _validate_acknowledged_price("0.00", "EUR", p2, acknowledged_contingent=False)
    assert _validate_acknowledged_price("0.00", "EUR", p2, acknowledged_contingent=True) == (
        Decimal("0.00"),
        "EUR",
    )

    # Case 3: requiresContingent=True + money=0.00 EUR
    p3 = _parse_pricing_info(
        {"usable": True, "requiresContingent": True, "money": {"amount": "0.00", "currency": "EUR"}}
    )
    assert p3.classification == CostClassification.CONTINGENT_REQUIRED
    assert p3.consumes_contingent is True
    with pytest.raises(ServiceValidationError, match="contingent"):
        _validate_acknowledged_price("0.00", "EUR", p3, acknowledged_contingent=False)
    assert _validate_acknowledged_price("0.00", "EUR", p3, acknowledged_contingent=True) == (
        Decimal("0.00"),
        "EUR",
    )

    # Paid + consumes_contingent must also block if acknowledged_contingent=False
    p4 = _parse_pricing_info(
        {"usable": True, "voucherRequired": True, "money": {"amount": "5.00", "currency": "EUR"}}
    )
    assert p4.classification == CostClassification.PAID
    assert p4.consumes_contingent is True
    with pytest.raises(ServiceValidationError, match="contingent"):
        _validate_acknowledged_price("5.00", "EUR", p4, acknowledged_contingent=False)


# ======================================================================
# PHASE 3: CLASS CONFIRMATION SUMMARY MUST INCLUDE MONETARY COST & DURATION
# ======================================================================


@pytest.mark.asyncio
async def test_phase3_prepare_operation_class_includes_cost_currency_and_duration(
    hass: HomeAssistant,
) -> None:
    """prepare_operation for book_class always shows price, currency, start-end, and duration."""
    st = datetime(2027, 1, 5, 18, 0, tzinfo=TZ_MADRID)
    en = datetime(2027, 1, 5, 18, 45, tzinfo=TZ_MADRID)
    paid_class = CourseSession(
        course_id=777,
        benefit_id=None,
        name="BOXING PRO",
        start=st,
        end=en,
        studio_id=DEMO_STUDIO_ID,
        studio_name=DEMO_STUDIO_NAME,
        booked_participants=2,
        max_participants=12,
        waiting_list_active=False,
        canceled=False,
        pricing=PricingInfo(
            classification=CostClassification.PAID,
            amount=Decimal("9.50"),
            currency="EUR",
            consumes_contingent=True,
        ),
    )
    client = build_mock_client(member_mode=True)
    client.async_get_courses = AsyncMock(return_value=[paid_class])
    entry = _member_entry(allow_writes=True, allow_contingent=True)
    entry.add_to_hass(hass)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        prep = await hass.services.async_call(
            DOMAIN,
            SERVICE_PREPARE_OPERATION,
            {
                "operation_type": "book_class",
                "requester_id": "owner-1",
                "chat_id": "chat-1",
                "course_id": 777,
                "class_name": "BOXING PRO",
                "start_datetime": st.isoformat(),
                "end_datetime": en.isoformat(),
            },
            blocking=True,
            return_response=True,
        )
        summary = prep["summary"]
        assert "9.50 EUR" in summary
        assert "18:00" in summary and "18:45" in summary
        assert "45 min" in summary
        assert "bono/prestación" in summary
        assert DEMO_STUDIO_NAME in summary


# ======================================================================
# PHASE 11: FULL START-TO-END SLOT FILTERING & TIMEZONE-EXACT EXPIRY
# ======================================================================


def test_phase11_slot_filter_full_containment_and_timezones() -> None:
    """Reproduces Codex Phase 11: 17:50-18:10 and 18:00-18:20 excluded for 16:00-18:00."""
    day = date(2026, 12, 30)
    flt_full = SlotFilter(
        weekdays=("mon", "tue", "wed", "thu", "fri", "sat", "sun"),
        time_from="16:00",
        time_to="18:00",
        match_mode=SLOT_MATCH_MODE_FULL,
    )
    expected = [
        ("15:40", "16:00", False),
        ("16:00", "16:20", True),
        ("16:20", "16:40", True),
        ("17:40", "18:00", True),
        ("17:50", "18:10", False),
        ("18:00", "18:20", False),
    ]
    for s_hm, e_hm, want in expected:
        assert flt_full.matches(_slot_at(day, s_hm, e_hm), "Europe/Madrid") is want

    # Explicit start_only mode still accepts 17:50-18:10 and 18:00-18:20 when requested
    flt_start = SlotFilter(
        weekdays=("mon", "tue", "wed", "thu", "fri", "sat", "sun"),
        time_from="16:00",
        time_to="18:00",
        match_mode=SLOT_MATCH_MODE_START_ONLY,
    )
    assert flt_start.matches(_slot_at(day, "17:50", "18:10"), "Europe/Madrid") is True

    # Overnight window (22:00-02:00) & Canary timezone & Year boundary (Dec 31 -> Jan 1)
    flt_night = SlotFilter(
        weekdays=("mon", "tue", "wed", "thu", "fri", "sat", "sun"),
        time_from="22:00",
        time_to="02:00",
    )
    nye = date(2026, 12, 31)
    assert flt_night.matches(_slot_at(nye, "23:40", "00:00", tz=TZ_CANARY), "Atlantic/Canary") is True
    assert flt_night.matches(_slot_at(nye, "23:50", "00:10", tz=TZ_CANARY), "Atlantic/Canary") is True
    assert flt_night.matches(_slot_at(date(2027, 1, 1), "01:50", "02:10", tz=TZ_CANARY), "Atlantic/Canary") is False


def test_phase11_watch_expiry_club_timezone_and_future_dates() -> None:
    """Expiry uses club local timezone (never Dec 31 01:00 CET) and respects >72h dates."""
    now_utc = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)
    exp = compute_watch_expiry(
        end_date=date(2026, 12, 30),
        time_to="18:00",
        zone_id="Europe/Madrid",
        match_mode=SLOT_MATCH_MODE_FULL,
        service_duration_minutes=20,
        now_utc=now_utc,
    )
    # Last valid 20-min slot inside 16:00-18:00 starts at 17:40 CET (16:40 UTC)
    assert exp.astimezone(TZ_MADRID) == datetime(2026, 12, 30, 17, 40, tzinfo=TZ_MADRID)

    # Date 10 days ahead must NOT be truncated at 72h when ttl_hours is omitted
    exp_10d = compute_watch_expiry(
        end_date=date(2027, 1, 7),
        time_to="20:00",
        zone_id="Europe/Madrid",
        service_duration_minutes=20,
        now_utc=now_utc,
    )
    assert exp_10d.astimezone(TZ_MADRID) == datetime(2027, 1, 7, 19, 40, tzinfo=TZ_MADRID)

    # Canary timezone (UTC+0 in winter)
    exp_canary = compute_watch_expiry(
        end_date=date(2026, 12, 30),
        time_to="18:00",
        zone_id="Atlantic/Canary",
        service_duration_minutes=20,
        now_utc=now_utc,
    )
    assert exp_canary.astimezone(TZ_CANARY) == datetime(2026, 12, 30, 17, 40, tzinfo=TZ_CANARY)
    assert exp_canary != exp


# ======================================================================
# PHASE 12 & REPLY PARSER: PREFERENCE RANKING & DETERMINISTIC PARSING
# ======================================================================


def test_reply_parser_deterministic_spanish_phrases() -> None:
    assert parse_user_reply("1").intent == "select_index"
    assert parse_user_reply("2️⃣").index == 2
    assert parse_user_reply("La segunda").index == 2
    assert parse_user_reply("Coge la segunda").index == 2
    assert parse_user_reply("Reserva la última").intent == "select_last"
    assert parse_user_reply("La más temprana").intent == "select_first"
    assert parse_user_reply("La de las 16:40").time_hhmm == "16:40"
    assert parse_user_reply("Cógela").intent == "confirm_single"
    assert parse_user_reply("Resérvala").intent == "confirm_single"
    assert parse_user_reply("Ninguna").intent == "decline_continue"
    assert parse_user_reply("Sigue buscando").intent == "decline_continue"
    assert parse_user_reply("Cancela la búsqueda").intent == "cancel_search"
    assert parse_user_reply("Olvídalo").intent == "cancel_search"
    assert parse_user_reply("Pausa la búsqueda").intent == "pause_search"
    assert parse_user_reply("Vuelve a buscar").intent == "resume_search"
    # Complex modifications and unrelated chat MUST fall through to Alfred/LLM (no hijacking!)
    assert parse_user_reply("Mejor busca entre las 18 y las 20").intent == "unknown"
    assert parse_user_reply("Enciende la luz del salón").intent == "unknown"
    assert parse_user_reply("¿Vamos más tarde?").intent == "unknown"
    assert parse_user_reply("Pon alarma 16:40").intent == "unknown"
    assert parse_user_reply("Es la primera vez que voy").intent == "unknown"


@pytest.mark.asyncio
async def test_adversarial_audit_p0_contingent_option_type_and_err_dedup_and_dst(
    hass: HomeAssistant,
) -> None:
    """Regression tests for Pro adversarial audit findings (P0/P1/P2)."""
    # 1. P0: benefitBookingOptionType=USAGE_REQUIRES_CONTINGENT parsed in single-appointment fetch
    class ContingentBenefitClient(PlanetFitnessClient):
        def __init__(self) -> None:
            self._email = None
            self._password = None
            self._inflight_availability = {}

        async def _request_json(self, *args: Any, **kwargs: Any) -> Any:
            return {
                "name": "PF Cuts VIP",
                "duration": 20,
                "benefitBookingOptionType": "USAGE_REQUIRES_CONTINGENT",
                "bookingInfo": {"usable": True, "state": "INCLUDED"},
                "slots": [],
            }

    c = ContingentBenefitClient()
    avail = await c.async_get_benefit_availability(DEMO_STUDIO_ID, DEMO_BENEFIT_MEN_ID, horizon_days=7)
    assert avail.pricing.consumes_contingent is True

    # 2. P1: :err: action_required keys are NOT pruned on subsequent polls (zero 5-min spam)
    target_day = date.today() + timedelta(days=2)
    s1 = _slot_at(target_day, "16:40", "17:00")
    wm = WatchManager(
        hass, "entry-err-spam", studio_id=DEMO_STUDIO_ID, studio_name=DEMO_STUDIO_NAME
    )
    w = await wm.async_create(
        label="No spam",
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=target_day,
        end_date=target_day,
        time_from="16:00",
        time_to="18:00",
        mode=WatchMode.AUTO_BOOK,
        authorize_auto_book=True,
        requester_id="owner-1",
        chat_id="chat-home",
    )
    paid_av = make_availability(
        slots=(s1,),
        pricing=PricingInfo(
            classification=CostClassification.PAID, amount=Decimal("12.00"), currency="EUR"
        ),
    )
    evs1 = await wm.async_evaluate(
        {DEMO_BENEFIT_MEN_ID: paid_av},
        now_local=datetime.now(TZ_MADRID),
        now_utc=datetime.now(UTC),
        club_name=DEMO_STUDIO_NAME,
        entry_id="entry-err-spam",
        allow_auto_booking=True,
    )
    evs2 = await wm.async_evaluate(
        {DEMO_BENEFIT_MEN_ID: paid_av},
        now_local=datetime.now(TZ_MADRID),
        now_utc=datetime.now(UTC),
        club_name=DEMO_STUDIO_NAME,
        entry_id="entry-err-spam",
        allow_auto_booking=True,
    )
    assert len(evs1) == 1
    assert len(evs2) == 0  # Must NOT re-fire every poll!

    # 3. P1: Scope broadening via update_watch ALWAYS revokes prior AUTO_BOOK pre-auth
    updated = await wm.async_update(w.watch_id, time_to="20:00", reauthorize_auto_book=True)
    assert updated.pre_authorization is not None and not updated.pre_authorization.is_active
    assert updated.mode == WatchMode.NOTIFY_AND_SELECT

    # 4. P2: Public summary omits booked_booking_id & requester_id
    pub = updated.as_dict(include_private=False)
    assert "booked_booking_id" not in pub
    assert "requester_id" not in pub
    await wm.async_remove_storage()

    # 5. P2: Overnight watch expiry adds +1 day when time_to < time_from
    exp_night = compute_watch_expiry(
        end_date=date(2026, 12, 30),
        time_from="22:00",
        time_to="02:00",
        zone_id="Europe/Madrid",
        service_duration_minutes=20,
        now_utc=datetime(2026, 12, 28, 8, 0, tzinfo=UTC),
    )
    assert exp_night.astimezone(TZ_MADRID) == datetime(2026, 12, 31, 1, 40, tzinfo=TZ_MADRID)

    # 6. P2: Fall-back DST slot (02:40+02:00 -> 02:10+01:00 = 30 min real duration) accepted!
    dst_st = datetime.fromisoformat("2026-10-25T02:40:00+02:00")
    dst_en = datetime.fromisoformat("2026-10-25T02:10:00+01:00")
    dst_slot = AppointmentSlot(
        studio_id=DEMO_STUDIO_ID,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start=dst_st,
        end=dst_en,
        raw_start=dst_st.isoformat(),
        raw_end=dst_en.isoformat(),
    )
    flt_dst = SlotFilter(
        weekdays=("mon", "tue", "wed", "thu", "fri", "sat", "sun"),
        time_from="01:00",
        time_to="04:00",
    )
    assert flt_dst.matches(dst_slot, "Europe/Madrid") is True


# ======================================================================
# PHASE 19: END-TO-END TESTS A THROUGH N + ZERO-AI PROOF (PHASE 18)
# ======================================================================


@pytest.mark.asyncio
async def test_e2e_a_auto_book_full_flow_and_zero_ai_calls(hass: HomeAssistant) -> None:
    """PRUEBA A + FASE 18: Auto-book ignores out-of-window & 17:50-18:10, books 16:40-17:00 once, 0 AI calls."""
    ai_calls = 0

    async def forbidden_ai_call(*args: Any, **kwargs: Any) -> None:
        nonlocal ai_calls
        ai_calls += 1
        raise AssertionError("AI/LLM must NEVER be called during autonomous watch polling")

    target_day = date.today() + timedelta(days=2)
    s_outside = _slot_at(target_day, "14:00", "14:20")
    s_overflow = _slot_at(target_day, "17:50", "18:10")
    s_valid = _slot_at(target_day, "16:40", "17:00")
    booked = make_booking(
        booking_id="bk-auto-1",
        numeric_id=9001,
        start=s_valid.start,
        end=s_valid.end,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        resource_ids=s_valid.resource_ids,
    )

    client = build_mock_client(member_mode=True, slots=(), bookings=[])
    client.async_book_single_appointment = AsyncMock(return_value={"id": 9001})
    entry = _member_entry(allow_writes=True, allow_auto=True)
    entry.add_to_hass(hass)

    hass.services.async_register("conversation", "process", forbidden_ai_call)
    booked_events: list[Event] = []
    hass.bus.async_listen(EVENT_WATCH_BOOKED, booked_events.append)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        watch = await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "PF Cuts Hombre tarde",
                "start_date": target_day.isoformat(),
                "end_date": target_day.isoformat(),
                "time_from": "16:00",
                "time_to": "18:00",
                "mode": WatchMode.AUTO_BOOK.value,
                "authorize_auto_book": True,
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "max_cost_amount": "0.00",
                "authorized_currency": "EUR",
            },
            blocking=True,
            return_response=True,
        )
        wid = watch["watch_id"]

        # Poll 1: outside window + 17:50-18:10 overflow -> 0 bookings!
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s_outside, s_overflow))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert client.async_book_single_appointment.await_count == 0
        assert len(booked_events) == 0

        # Poll 2: valid 16:40-17:00 appears -> books ONCE, confirms in Mis reservas, finishes watch!
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s_outside, s_overflow, s_valid))
        )
        client.async_get_bookings = AsyncMock(side_effect=[[], [booked], [booked]])
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()

        assert client.async_book_single_appointment.await_count == 1
        assert len(booked_events) == 1
        assert "✅ ¡Cita reservada!" in booked_events[0].data["message_text"]
        assert "16:40-17:00" in booked_events[0].data["message_text"]

        # Poll 3: watch is terminal (BOOKED) -> NEVER books a second appointment!
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert client.async_book_single_appointment.await_count == 1
        detail = await hass.services.async_call(
            DOMAIN, SERVICE_GET_WATCH, {"watch_id": wid}, blocking=True, return_response=True
        )
        assert detail["status"] == WatchStatus.BOOKED.value
        assert detail["auto_book_authorized"] is False
        assert ai_calls == 0


@pytest.mark.asyncio
async def test_e2e_b_c_d_e_f_g_m_n_selection_replies_security_and_dedup(
    hass: HomeAssistant,
) -> None:
    """PRUEBAS B, C, D, E, F, G, M, N: conversational selection, single option, vanished slot,
    update/cancel search, ambiguity, unauthorized participant rejection, and duplicate message dedup."""
    target_day = date.today() + timedelta(days=2)
    s1 = _slot_at(target_day, "16:00", "16:20")
    s2 = _slot_at(target_day, "16:40", "17:00")
    s3 = _slot_at(target_day, "17:20", "17:40")
    bk2 = make_booking(
        booking_id="bk-sel-2",
        numeric_id=8002,
        start=s2.start,
        end=s2.end,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        resource_ids=s2.resource_ids,
    )

    client = build_mock_client(member_mode=True, slots=(), bookings=[])
    client.async_book_single_appointment = AsyncMock(return_value={"id": 8002})
    entry = _member_entry(allow_writes=True, allow_auto=False)
    entry.add_to_hass(hass)

    matched_events: list[Event] = []
    hass.bus.async_listen(EVENT_WATCH_MATCHED, matched_events.append)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # PRUEBA B: Create NOTIFY_AND_SELECT watch
        w = await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "PF Cuts selección",
                "start_date": target_day.isoformat(),
                "end_date": target_day.isoformat(),
                "time_from": "16:00",
                "time_to": "18:00",
                "mode": WatchMode.NOTIFY_AND_SELECT.value,
                "requester_id": "owner-1",
                "chat_id": "chat-home",
            },
            blocking=True,
            return_response=True,
        )
        assert w["watch_id"]

        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s1, s2, s3))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert len(matched_events) == 1
        assert "1️⃣ 16:00-16:20" in matched_events[0].data["message_text"]
        assert "2️⃣ 16:40-17:00" in matched_events[0].data["message_text"]
        assert "3️⃣ 17:20-17:40" in matched_events[0].data["message_text"]

        # PRUEBA M: Another group member replies "2" -> REJECTED without mutating owner's selection!
        m_res = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {
                "text": "2",
                "requester_id": "other-user",
                "chat_id": "chat-home",
                "message_id": "wa-msg-other",
            },
            blocking=True,
            return_response=True,
        )
        assert m_res["action"] == "unauthorized_requester"
        assert m_res["executed"] is False
        assert client.async_book_single_appointment.await_count == 0

        # Ambiguous single-word confirmation ("cógela") when 3 options exist -> asks clarification
        amb_res = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {
                "text": "cógela",
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "message_id": "wa-msg-amb",
            },
            blocking=True,
            return_response=True,
        )
        assert amb_res["action"] == "clarification_required"
        assert amb_res["executed"] is False

        # PRUEBA B + N: Owner replies "La segunda" with message_id -> books 16:40 ONLY; duplicate delivery ignored!
        client.async_get_bookings = AsyncMock(side_effect=[[], [bk2], [bk2]])
        b_res = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {
                "text": "La segunda",
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "message_id": "wa-msg-2",
            },
            blocking=True,
            return_response=True,
        )
        assert b_res["handled"] is True
        assert b_res["executed"] is True
        assert b_res["selected_option"]["local_time_label"] == "16:40-17:00"
        assert client.async_book_single_appointment.await_count == 1

        # PRUEBA N: Duplicate delivery of exact same wa-msg-2 -> ignored, zero second write!
        dup_res = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {
                "text": "La segunda",
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "message_id": "wa-msg-2",
            },
            blocking=True,
            return_response=True,
        )
        assert dup_res["action"] == "duplicate_ignored"
        assert client.async_book_single_appointment.await_count == 1

        # PRUEBA C: Single option presented -> "Cógela" books that exact slot!
        s_one = _slot_at(target_day, "17:00", "17:20")
        bk_one = make_booking(
            booking_id="bk-one",
            numeric_id=8003,
            start=s_one.start,
            end=s_one.end,
            benefit_id=DEMO_BENEFIT_MEN_ID,
            resource_ids=s_one.resource_ids,
        )
        client.async_book_single_appointment = AsyncMock(return_value={"id": 8003})
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=())
        )
        client.async_get_bookings = AsyncMock(return_value=[])
        await entry.runtime_data.cuts.async_refresh()
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "Una sola opción",
                "start_date": target_day.isoformat(),
                "end_date": target_day.isoformat(),
                "time_from": "16:00",
                "time_to": "18:00",
                "mode": WatchMode.NOTIFY_AND_SELECT.value,
                "requester_id": "owner-1",
                "chat_id": "chat-home",
            },
            blocking=True,
            return_response=True,
        )
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s_one,))
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()

        client.async_get_bookings = AsyncMock(side_effect=[[], [bk_one], [bk_one]])
        c_res = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {
                "text": "Cógela",
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "message_id": "wa-msg-single",
            },
            blocking=True,
            return_response=True,
        )
        assert c_res["executed"] is True
        assert c_res["selected_option"]["local_time_label"] == "17:00-17:20"

        # PRUEBA D: Selected slot vanished right before booking -> NO unauthorized alternative booked!
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=())
        )
        await entry.runtime_data.cuts.async_refresh()
        wd = await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "Hueco fugaz",
                "start_date": target_day.isoformat(),
                "end_date": target_day.isoformat(),
                "time_from": "16:00",
                "time_to": "18:00",
                "mode": WatchMode.NOTIFY_AND_SELECT.value,
                "requester_id": "owner-1",
                "chat_id": "chat-home",
            },
            blocking=True,
            return_response=True,
        )
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s1,))
        )
        await entry.runtime_data.cuts.async_refresh()
        # Slot s1 disappears and s3 appears instead -> must NOT book s3!
        client.async_book_single_appointment = AsyncMock(return_value={"id": 9999})
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s3,))
        )
        d_res = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {
                "text": "1",
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "message_id": "wa-msg-vanished",
            },
            blocking=True,
            return_response=True,
        )
        assert d_res["executed"] is False
        assert d_res["outcome"] == "slot_unavailable"
        assert client.async_book_single_appointment.await_count == 0

        # PRUEBA E: Update watch filters invalidates old selection context
        upd = await hass.services.async_call(
            DOMAIN,
            SERVICE_UPDATE_WATCH,
            {"watch_id": wd["watch_id"], "time_from": "18:00", "time_to": "20:00"},
            blocking=True,
            return_response=True,
        )
        assert upd["time_from"] == "18:00"
        assert upd["has_pending_selection"] is False

        # PRUEBA F: Cancel watch via reply ("Deja de buscar") cancels ONLY search, never real bookings!
        client.async_cancel_booking = AsyncMock()
        f_res = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {
                "text": "Deja de buscar",
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "message_id": "wa-msg-cancel",
            },
            blocking=True,
            return_response=True,
        )
        assert f_res["action"] == "watch_canceled"
        assert client.async_cancel_booking.await_count == 0

        # PRUEBA G: Two simultaneous active selections in same chat -> ambiguous reply asks clarification!
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=())
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "Búsqueda A",
                "start_date": target_day.isoformat(),
                "end_date": target_day.isoformat(),
                "time_from": "16:00",
                "time_to": "18:00",
                "mode": WatchMode.NOTIFY_AND_SELECT.value,
                "requester_id": "owner-1",
                "chat_id": "chat-home",
            },
            blocking=True,
            return_response=True,
        )
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "Búsqueda B",
                "start_date": target_day.isoformat(),
                "end_date": target_day.isoformat(),
                "time_from": "16:00",
                "time_to": "18:00",
                "mode": WatchMode.NOTIFY_AND_SELECT.value,
                "requester_id": "owner-1",
                "chat_id": "chat-home",
            },
            blocking=True,
            return_response=True,
        )
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s1,))
        )
        await entry.runtime_data.cuts.async_refresh()
        g_res = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {
                "text": "1",
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "message_id": "wa-msg-multi",
            },
            blocking=True,
            return_response=True,
        )
        assert g_res["action"] == "ambiguous_watch"
        assert g_res["executed"] is False


@pytest.mark.asyncio
async def test_e2e_h_i_j_k_restart_recovery_unexpected_cost_contingent_and_unknown_result(
    hass: HomeAssistant,
) -> None:
    """PRUEBAS H, I, J, K: restart mid-booking recovery, unexpected cost block, contingent block, unknown_result."""
    target_day = date.today() + timedelta(days=2)
    s1 = _slot_at(target_day, "16:40", "17:00")

    # --- PRUEBA H: Watch persisted in BOOKING_IN_PROGRESS reconciles cleanly after restart ---
    wm = WatchManager(
        hass,
        "entry-restart-test",
        studio_id=DEMO_STUDIO_ID,
        studio_name=DEMO_STUDIO_NAME,
        zone_id="Europe/Madrid",
        account_hash="acc1",
    )
    w = await wm.async_create(
        label="Restart test",
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=target_day,
        end_date=target_day,
        time_from="16:00",
        time_to="18:00",
        mode=WatchMode.AUTO_BOOK,
        authorize_auto_book=True,
        requester_id="owner-1",
        chat_id="chat-home",
    )
    await wm.async_set_status(
        w.watch_id,
        WatchStatus.BOOKING_IN_PROGRESS,
        pending_booking={
            "entry_id": "entry-restart-test",
            "account_hash": "acc1",
            "studio_id": DEMO_STUDIO_ID,
            "slot_key": s1.stable_key,
            "benefit_id": DEMO_BENEFIT_MEN_ID,
            "resource_ids": list(s1.resource_ids),
            "item_type": "APPOINTMENT",
            "title": "PF Cuts Hombre",
            "start": s1.start.isoformat(),
            "end": s1.end.isoformat(),
            "exclude_booking_ids": [],
        },
    )
    # Simulate restart by creating a fresh WatchManager reading from Store
    wm2 = WatchManager(
        hass,
        "entry-restart-test",
        studio_id=DEMO_STUDIO_ID,
        studio_name=DEMO_STUDIO_NAME,
        zone_id="Europe/Madrid",
        account_hash="acc1",
    )
    bk = make_booking(
        booking_id="bk-after-restart",
        start=s1.start,
        end=s1.end,
        benefit_id=DEMO_BENEFIT_MEN_ID,
        resource_ids=s1.resource_ids,
    )
    auto_cb = AsyncMock()
    evs = await wm2.async_evaluate(
        {DEMO_BENEFIT_MEN_ID: make_availability(slots=(s1,))},
        now_local=datetime.now(TZ_MADRID),
        now_utc=datetime.now(UTC),
        club_name=DEMO_STUDIO_NAME,
        entry_id="entry-restart-test",
        allow_auto_booking=True,
        auto_book_callback=auto_cb,
        reconcile_bookings=AsyncMock(
            return_value=BookingsFetchResult(
                bookings=(bk,),
                raw_booking_ids=frozenset({"bk-after-restart"}),
            )
        ),
    )
    assert any(e["event_type"] == EVENT_WATCH_BOOKED for e in evs)
    # Must NEVER issue a duplicate booking!
    assert auto_cb.await_count == 0
    await wm2.async_remove_storage()

    # --- PRUEBA I (unexpected cost > 0.00) & PRUEBA J (0.00 + consumes_contingent) ---
    client = build_mock_client(member_mode=True, slots=(), bookings=[])
    client.async_book_single_appointment = AsyncMock(return_value={"id": 777})
    entry = _member_entry(allow_writes=True, allow_auto=True, allow_contingent=False)
    entry.add_to_hass(hass)

    action_req_events: list[Event] = []
    unknown_events: list[Event] = []
    hass.bus.async_listen(EVENT_WATCH_ACTION_REQUIRED, action_req_events.append)
    hass.bus.async_listen(EVENT_WATCH_UNKNOWN_RESULT, unknown_events.append)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        wi = await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "Coste inesperado",
                "start_date": target_day.isoformat(),
                "end_date": target_day.isoformat(),
                "time_from": "16:00",
                "time_to": "18:00",
                "mode": WatchMode.AUTO_BOOK.value,
                "authorize_auto_book": True,
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "max_cost_amount": "0.00",
                "authorized_currency": "EUR",
            },
            blocking=True,
            return_response=True,
        )
        # Paid slot 15.00 EUR -> BLOCKED + action_required event!
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(
                slots=(s1,),
                pricing=PricingInfo(
                    classification=CostClassification.PAID,
                    amount=Decimal("15.00"),
                    currency="EUR",
                ),
            )
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert client.async_book_single_appointment.await_count == 0
        assert any(
            e.data["watch_id"] == wi["watch_id"]
            and e.data["reason"] == "cost_exceeds_authorized_max"
            for e in action_req_events
        )
        await hass.services.async_call(
            DOMAIN, SERVICE_CANCEL_WATCH, {"watch_id": wi["watch_id"]}, blocking=True, return_response=True
        )

        # PRUEBA J: 0.00 EUR + consumes_contingent=True -> BLOCKED when allow_contingent=False!
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(
                slots=(s1,),
                pricing=PricingInfo(
                    classification=CostClassification.FREE,
                    amount=Decimal("0.00"),
                    currency="EUR",
                    consumes_contingent=True,
                ),
            )
        )
        await entry.runtime_data.cuts.async_refresh()
        wj = await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "Prestación limitada",
                "start_date": target_day.isoformat(),
                "end_date": target_day.isoformat(),
                "time_from": "16:00",
                "time_to": "18:00",
                "mode": WatchMode.AUTO_BOOK.value,
                "authorize_auto_book": True,
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "max_cost_amount": "0.00",
                "authorized_currency": "EUR",
                "allow_contingent": False,
            },
            blocking=True,
            return_response=True,
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert client.async_book_single_appointment.await_count == 0
        assert any(
            e.data["watch_id"] == wj["watch_id"]
            and e.data["reason"] == "contingent_not_authorized"
            for e in action_req_events
        )
        await hass.services.async_call(
            DOMAIN, SERVICE_CANCEL_WATCH, {"watch_id": wj["watch_id"]}, blocking=True, return_response=True
        )

        # PRUEBA K: Write errors + reconciliation returns incomplete list -> UNKNOWN_RESULT & halts writes!
        wk = await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_WATCH,
            {
                "label": "Resultado indeterminado",
                "start_date": target_day.isoformat(),
                "end_date": target_day.isoformat(),
                "time_from": "16:00",
                "time_to": "18:00",
                "mode": WatchMode.AUTO_BOOK.value,
                "authorize_auto_book": True,
                "requester_id": "owner-1",
                "chat_id": "chat-home",
                "max_cost_amount": "0.00",
                "authorized_currency": "EUR",
            },
            blocking=True,
            return_response=True,
        )
        client.async_get_benefit_availability = AsyncMock(
            return_value=make_availability(slots=(s1,))
        )
        client.async_book_single_appointment = AsyncMock(
            side_effect=PlanetFitnessTransientError("timeout")
        )
        client.async_get_bookings_detailed = AsyncMock(
            side_effect=[
                BookingsFetchResult(bookings=()),  # complete pre-POST check
                BookingsFetchResult(bookings=(), skipped_records=1, truncated=False),
                BookingsFetchResult(bookings=(), skipped_records=1, truncated=False),
                BookingsFetchResult(bookings=(), skipped_records=1, truncated=False),
                BookingsFetchResult(bookings=(), skipped_records=1, truncated=False),
            ]
        )
        with patch("custom_components.planet_fitness_es.services.RECONCILE_READ_DELAY_SECONDS", 0):
            await entry.runtime_data.cuts.async_refresh()
            await hass.async_block_till_done()

        assert len(unknown_events) == 1
        assert client.async_book_single_appointment.await_count == 1
        # Next poll must NOT attempt a second booking!
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()
        assert client.async_book_single_appointment.await_count == 1
        st_k = await hass.services.async_call(
            DOMAIN, SERVICE_GET_WATCH, {"watch_id": wk["watch_id"]}, blocking=True, return_response=True
        )
        assert st_k["status"] == WatchStatus.UNKNOWN_RESULT.value


# ======================================================================
# PHASE 17 & 18: 24H / 7D SIMULATED CLOCK ZERO-AI & 1/3/5/10 WATCH SCALING
# ======================================================================


@pytest.mark.asyncio
async def test_phase17_18_24h_7d_zero_ai_simulation_and_shared_http_scaling(
    hass: HomeAssistant,
) -> None:
    """Check watch expiry and high-level availability calls shared by up to 10 watches."""
    # 1. Verify adaptive polling tiers & 7-day simulated clock expiry with 0 AI calls
    start_utc = datetime(2027, 1, 1, 9, 0, tzinfo=UTC)
    start_local = start_utc.astimezone(TZ_MADRID)
    wm = WatchManager(
        hass,
        "entry-sim-clock",
        studio_id=DEMO_STUDIO_ID,
        studio_name=DEMO_STUDIO_NAME,
        zone_id="Europe/Madrid",
    )
    # 0 watches -> idle 15 min
    assert (
        wm.recommended_poll_interval_minutes(start_local, default_interval=10)
        == ADAPTIVE_POLL_IDLE_MINUTES
    )
    # Watch >7 days out -> 15 min
    w_far = await wm.async_create(
        label="Far",
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=date(2027, 1, 12),
        end_date=date(2027, 1, 12),
        time_from="16:00",
        time_to="18:00",
        now_utc=start_utc,
    )
    assert (
        wm.recommended_poll_interval_minutes(start_local, default_interval=10)
        == ADAPTIVE_POLL_FAR_MINUTES
    )
    # Watch 4 days out -> 10 min
    w_mid = await wm.async_create(
        label="Mid",
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=date(2027, 1, 5),
        end_date=date(2027, 1, 5),
        time_from="16:00",
        time_to="18:00",
        now_utc=start_utc,
    )
    assert (
        wm.recommended_poll_interval_minutes(start_local, default_interval=10)
        == ADAPTIVE_POLL_MID_MINUTES
    )
    # Watch within 48h -> 5 min
    w_near = await wm.async_create(
        label="Near 24h",
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=date(2027, 1, 2),
        end_date=date(2027, 1, 2),
        time_from="16:00",
        time_to="18:00",
        now_utc=start_utc,
    )
    assert (
        wm.recommended_poll_interval_minutes(start_local, default_interval=10)
        == ADAPTIVE_POLL_NEAR_MINUTES
    )

    # The local engine must make no service calls, including to unregistered AI services.
    expired_ids: list[str] = []
    cursor = start_utc
    end_sim = start_utc + timedelta(days=7)
    evaluations = 0
    with patch.object(
        type(hass.services), "async_call", side_effect=AssertionError("Unexpected HA service call")
    ) as service_calls:
        while cursor < end_sim:
            local = cursor.astimezone(TZ_MADRID)
            evs = await wm.async_evaluate(
                {DEMO_BENEFIT_MEN_ID: make_availability(slots=())},
                now_local=local,
                now_utc=cursor,
                club_name=DEMO_STUDIO_NAME,
                entry_id="entry-sim-clock",
            )
            evaluations += 1
            expired_ids.extend(
                ev["payload"]["watch_id"]
                for ev in evs
                if ev["event_type"] == EVENT_WATCH_EXPIRED
            )
            interval = wm.recommended_poll_interval_minutes(local, default_interval=10)
            assert interval in (5, 10, 15)
            cursor += timedelta(minutes=interval)
        service_calls.assert_not_called()
    assert evaluations >= 7 * 24 * 4
    assert w_near.watch_id in expired_ids
    assert w_mid.watch_id in expired_ids
    assert w_far.watch_id not in expired_ids  # Jan 12 is still active!
    await wm.async_remove_storage()

    # 2. Measure shared client calls. Transport requests are measured in the 0.6 suite.
    from homeassistant.const import EVENT_CALL_SERVICE
    from homeassistant.core import callback

    domains: set[str] = set()

    @callback
    def _record_domain(event: Event) -> None:
        domains.add(str(event.data["domain"]).lower())

    unsubscribe = hass.bus.async_listen(EVENT_CALL_SERVICE, _record_domain)
    target_day = date.today() + timedelta(days=2)
    client = build_mock_client(member_mode=True, slots=(), bookings=[])
    entry = _member_entry(allow_writes=False, allow_auto=False)
    entry.add_to_hass(hass)

    with patch(
        "custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        counts_per_poll: dict[int, int] = {}
        for n_watches in (0, 1, 3, 5, 10):
            current = await hass.services.async_call(
                DOMAIN, SERVICE_LIST_WATCHES, {}, blocking=True, return_response=True
            )
            while current["watches_count"] < n_watches:
                idx = current["watches_count"] + 1
                await hass.services.async_call(
                    DOMAIN,
                    SERVICE_CREATE_WATCH,
                    {
                        "label": f"Watch #{idx}",
                        "start_date": target_day.isoformat(),
                        "end_date": target_day.isoformat(),
                        "time_from": "16:00",
                        "time_to": "18:00",
                    },
                    blocking=True,
                    return_response=True,
                )
                current = await hass.services.async_call(
                    DOMAIN, SERVICE_LIST_WATCHES, {}, blocking=True, return_response=True
                )

            client.async_get_benefit_availability.reset_mock()
            await entry.runtime_data.cuts.async_refresh()
            await hass.async_block_till_done()
            counts_per_poll[n_watches] = client.async_get_benefit_availability.await_count

        # One availability call for each poll, independently of watch count.
        assert counts_per_poll == {0: 1, 1: 1, 3: 1, 5: 1, 10: 1}

        # Verify ActiveWatchesSensor + pause/resume/authorize/revoke/cancel_all/history services
        state = hass.states.get(
            "sensor.planet_fitness_club_demo_madrid_active_watches"
        )
        assert state is not None
        assert state.state == "10"
        assert "requester_id" not in str(state.attributes)

        listed = await hass.services.async_call(
            DOMAIN, SERVICE_LIST_WATCHES, {}, blocking=True, return_response=True
        )
        first_id = listed["watches"][0]["watch_id"]
        paused = await hass.services.async_call(
            DOMAIN, SERVICE_PAUSE_WATCH, {"watch_id": first_id}, blocking=True, return_response=True
        )
        assert paused["status"] == WatchStatus.PAUSED.value
        resumed = await hass.services.async_call(
            DOMAIN, SERVICE_RESUME_WATCH, {"watch_id": first_id}, blocking=True, return_response=True
        )
        assert resumed["status"] == WatchStatus.WAITING_FOR_AVAILABILITY.value
        auth = await hass.services.async_call(
            DOMAIN,
            SERVICE_AUTHORIZE_AUTO_BOOKING,
            {"watch_id": first_id, "requester_id": "owner-1", "chat_id": "chat-home"},
            blocking=True,
            return_response=True,
        )
        assert auth["auto_book_authorized"] is True
        rev = await hass.services.async_call(
            DOMAIN, SERVICE_REVOKE_AUTO_BOOKING, {"watch_id": first_id}, blocking=True, return_response=True
        )
        assert rev["auto_book_authorized"] is False
        matches = await hass.services.async_call(
            DOMAIN, SERVICE_GET_WATCH_MATCHES, {"watch_id": first_id}, blocking=True, return_response=True
        )
        assert matches["watch_id"] == first_id
        hist = await hass.services.async_call(
            DOMAIN, SERVICE_GET_WATCH_HISTORY, {}, blocking=True, return_response=True
        )
        assert hist["count"] > 0
        canceled = await hass.services.async_call(
            DOMAIN, SERVICE_CANCEL_ALL_WATCHES, {}, blocking=True, return_response=True
        )
        assert canceled["canceled_count"] == 10
        await hass.async_block_till_done()
        unsubscribe()
        assert DOMAIN in domains
        assert not any(
            key in domain for domain in domains
            for key in ("conversation", "openai", "gemini", "groq", "llm", "ai_task")
        )


@pytest.mark.asyncio
async def test_phase12_preference_ranking_and_v3_to_v4_migration(
    hass: HomeAssistant,
) -> None:
    """Verify deterministic preference ranking (nearest_time, latest, preferred_days) and v3->v4 migration."""
    mon = date(2027, 1, 4)  # Monday
    tue = date(2027, 1, 5)  # Tuesday
    s_mon_16 = _slot_at(mon, "16:00", "16:20")
    s_mon_17 = _slot_at(mon, "17:00", "17:20")
    s_mon_1740 = _slot_at(mon, "17:40", "18:00")
    s_tue_16 = _slot_at(tue, "16:00", "16:20")
    av = make_availability(slots=(s_tue_16, s_mon_16, s_mon_17, s_mon_1740))

    wm = WatchManager(
        hass, "entry-pref", studio_id=DEMO_STUDIO_ID, studio_name=DEMO_STUDIO_NAME
    )
    w_near = await wm.async_create(
        label="Sobre las 5",
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=mon,
        end_date=tue,
        time_from="16:00",
        time_to="18:00",
        preference=SelectionPreference.NEAREST_TIME,
        preferred_time="17:00",
        preferred_days=("mon", "tue"),
        now_utc=datetime(2027, 1, 1, 8, 0, tzinfo=UTC),
    )
    ranked = w_near.rank_slots([(av, s) for s in av.slots])
    assert ranked[0][1] == s_mon_17  # Monday 17:00 wins!
    assert ranked[-1][1] == s_tue_16  # Tuesday ranked after Monday!

    w_latest = await wm.async_create(
        label="La más tarde",
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=mon,
        end_date=mon,
        time_from="16:00",
        time_to="18:00",
        preference=SelectionPreference.LATEST,
        now_utc=datetime(2027, 1, 1, 8, 0, tzinfo=UTC),
    )
    ranked_late = w_latest.rank_slots([(av, s_mon_16), (av, s_mon_17), (av, s_mon_1740)])
    assert ranked_late[0][1] == s_mon_1740
    await wm.async_remove_storage()

    # Migration v3 -> v4 preserves allow_booking_writes and defaults new write gates to False
    e_v3 = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={CONF_AUTH_MODE: AUTH_MODE_MEMBER, CONF_STUDIO_ID: DEMO_STUDIO_ID},
        options={CONF_ALLOW_BOOKING_WRITES: True},
    )
    e_v3.add_to_hass(hass)
    assert await async_migrate_entry(hass, e_v3) is True
    assert e_v3.version == 4
    assert e_v3.options[CONF_ALLOW_BOOKING_WRITES] is True
    assert e_v3.options[CONF_ALLOW_AUTO_BOOKING] is False
    assert e_v3.options[CONF_ALLOW_CONTINGENT_BOOKING] is False
    assert e_v3.options[CONF_ADAPTIVE_POLLING] is True


@pytest.mark.asyncio
async def test_api_inflight_availability_coalescing() -> None:
    """Two simultaneous availability calls for the same window coalesce into 1 HTTP request."""
    calls = 0

    class SlowAvailClient(PlanetFitnessClient):
        def __init__(self) -> None:
            self._email = None
            self._password = None
            self._inflight_availability = {}

        async def _request_json(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return {
                "name": "PF Cuts Hombre",
                "duration": 20,
                "bookingInfo": {"usable": True, "state": "MEMBER_ONLY"},
                "slots": [],
            }

    c = SlowAvailClient()
    r1, r2 = await asyncio.gather(
        c.async_get_benefit_availability(DEMO_STUDIO_ID, DEMO_BENEFIT_MEN_ID, horizon_days=7),
        c.async_get_benefit_availability(DEMO_STUDIO_ID, DEMO_BENEFIT_MEN_ID, horizon_days=7),
    )
    assert r1.benefit_name == r2.benefit_name == "PF Cuts Hombre"
    # 1 chunk GET + 1 next-available GET = 2 total (NOT 4!)
    assert calls == 2


@pytest.mark.asyncio
async def test_watch_store_v1_to_v2_migration_preserves_040_watches(
    hass: HomeAssistant,
) -> None:
    """Upgrading from 0.4.0 with an existing v1 watches Store must migrate cleanly to v2."""
    from homeassistant.helpers.storage import Store

    entry_id = "entry-v1-upgrade"
    v1_store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry_id}.watches")
    future_day = (date.today() + timedelta(days=4)).isoformat()
    await v1_store.async_save(
        {
            "watches": [
                {
                    "watch_id": "w040legacy",
                    "label": "Legacy 0.4.0 watch",
                    "benefit_id": DEMO_BENEFIT_MEN_ID,
                    "start_date": future_day,
                    "end_date": future_day,
                    "weekdays": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
                    "time_from": "17:00",
                    "time_to": "20:00",
                    "before_next_booking": False,
                    "expires_at": (datetime.now(UTC) + timedelta(days=5)).isoformat(),
                    "created_at": datetime.now(UTC).isoformat(),
                    "notified_keys": [],
                }
            ]
        }
    )

    wm = WatchManager(
        hass,
        entry_id,
        studio_id=DEMO_STUDIO_ID,
        studio_name=DEMO_STUDIO_NAME,
        zone_id="Europe/Madrid",
    )
    listed = await wm.async_list()
    assert len(listed) == 1
    assert listed[0]["watch_id"] == "w040legacy"
    assert listed[0]["label"] == "Legacy 0.4.0 watch"
    await wm.async_remove_storage()
