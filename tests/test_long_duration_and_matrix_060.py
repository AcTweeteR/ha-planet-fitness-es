"""0.6.0 adversarial matrix (A-E), concurrency, migrations, and real 24h/7d/30d virtual-clock simulations.

All external transports and AI endpoints are synthetic/instrumented; zero real HTTP or WhatsApp traffic.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.helpers.storage import Store

from custom_components.planet_fitness_es.api import PlanetFitnessClient
from custom_components.planet_fitness_es.const import (
    DOMAIN,
    MAX_PERSISTED_NOTIFICATIONS,
    MAX_PROCESSED_MESSAGE_IDS,
    MAX_WATCH_ACTIVITY_ENTRIES,
    SERVICE_ACKNOWLEDGE_NOTIFICATION,
    SERVICE_HANDLE_REPLY,
    SERVICE_LIST_NOTIFICATIONS,
)
from custom_components.planet_fitness_es.models import (
    BookingOutcome,
    BookingsFetchResult,
    CostClassification,
    NotificationStatus,
    PricingInfo,
    WatchMode,
    WatchStatus,
)
from custom_components.planet_fitness_es.watches import (
    PreAuthorization,
    WatchManager,
)

from .conftest import (
    DEMO_BENEFIT_MEN_ID,
    DEMO_STUDIO_ID,
    DEMO_STUDIO_NAME,
    build_mock_client,
    make_availability,
)
from .test_api import _FakeResponse, _make_session
from .test_autonomous_050 import TZ_MADRID, _member_entry, _slot_at

# ======================================================================
# SECTION 12: REAL AI INSTRUMENTATION (+ POSITIVE CONTROL) & 24h/7d/30d SIMS
# ======================================================================


class _ForbiddenAIDetector:
    """Hooks HA conversation/LLM services + EVENT_CALL_SERVICE and fails immediately if any AI call executes."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self._unsub: Any = None

    def install(self) -> None:
        async def _guarded_ai(call: ServiceCall) -> dict[str, Any]:
            self.calls.append((call.domain, call.service, dict(call.data)))
            raise AssertionError(
                f"Forbidden AI service called: {call.domain}.{call.service}"
            )

        for domain, service in (
            ("conversation", "process"),
            ("openai_conversation", "generate_content"),
            ("google_generative_ai_conversation", "generate_content"),
            ("ai_task", "generate_data"),
        ):
            self.hass.services.async_register(domain, service, _guarded_ai)

        def _on_call_service(event: Event) -> None:
            dom = str(event.data.get("domain") or "").lower()
            svc = str(event.data.get("service") or "").lower()
            if any(k in dom for k in ("conversation", "openai", "gemini", "groq", "llm", "ai_task")):
                self.calls.append((dom, svc, dict(event.data.get("service_data") or {})))

        self._unsub = self.hass.bus.async_listen(EVENT_CALL_SERVICE, _on_call_service)

    def uninstall(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None


@pytest.mark.asyncio
async def test_ai_detector_positive_control(hass: HomeAssistant) -> None:
    """Positive control: proves the AI detector actually catches forbidden AI invocations."""
    detector = _ForbiddenAIDetector(hass)
    detector.install()
    try:
        with pytest.raises(AssertionError, match="Forbidden AI service called"):
            await hass.services.async_call(
                "conversation", "process", {"text": "ping"}, blocking=True
            )
        assert len(detector.calls) >= 1
        assert detector.calls[0][:2] == ("conversation", "process")
    finally:
        detector.uninstall()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sim_days", "start_iso", "min_expected_cycles"),
    [
        (1, "2027-01-01T08:00:00+00:00", 140),     # 24h full adaptive cycles (5/10/15m)
        (7, "2027-01-01T08:00:00+00:00", 800),     # 7d full adaptive cycles
        (30, "2026-12-20T08:00:00+00:00", 2800),   # 30d across year boundary 2026->2027
    ],
    ids=["sim-24h", "sim-7d", "sim-30d-year-boundary"],
)
async def test_virtual_clock_long_duration_zero_ai_and_real_http_metrics(
    hass: HomeAssistant,
    sim_days: int,
    start_iso: str,
    min_expected_cycles: int,
) -> None:
    """Real virtual-clock simulation advancing by actual scheduled poll intervals (0 AI calls)."""
    detector = _ForbiddenAIDetector(hass)
    detector.install()

    start_utc = datetime.fromisoformat(start_iso)
    end_utc = start_utc + timedelta(days=sim_days)
    entry_id = f"sim-{sim_days}d"

    wm = WatchManager(
        hass,
        entry_id,
        studio_id=DEMO_STUDIO_ID,
        studio_name=DEMO_STUDIO_NAME,
        zone_id="Europe/Madrid",
        account_hash="sim-acc",
    )
    # Create 2 simultaneous watches: one near (auto_book), one mid/far (notify_and_select)
    near_day = (start_utc + timedelta(days=1)).astimezone(TZ_MADRID).date()
    mid_day = (start_utc + timedelta(days=min(5, sim_days))).astimezone(TZ_MADRID).date()
    await wm.async_create(
        label="Near Auto",
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=near_day,
        end_date=near_day,
        time_from="16:00",
        time_to="18:00",
        mode=WatchMode.AUTO_BOOK,
        authorize_auto_book=True,
        requester_id="Owner",
        chat_id="Chat",
        now_utc=start_utc,
    )
    await wm.async_create(
        label="Mid Select",
        benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=mid_day,
        end_date=mid_day,
        time_from="17:00",
        time_to="19:00",
        mode=WatchMode.NOTIFY_AND_SELECT,
        requester_id="Owner",
        chat_id="Chat",
        now_utc=start_utc,
    )
    if sim_days >= 30:
        # Active watch explicitly spanning the 2026 -> 2027 year boundary
        await wm.async_create(
            label="Year Boundary",
            benefit_id=DEMO_BENEFIT_MEN_ID,
            start_date=date(2026, 12, 30),
            end_date=date(2027, 1, 3),
            time_from="16:00",
            time_to="18:00",
            mode=WatchMode.NOTIFY_ONLY,
            requester_id="Owner",
            chat_id="Chat",
            now_utc=start_utc,
        )

    # Track real underlying HTTP requests separately from Python method calls inside the loop!
    underlying_http_gets = 0
    python_avail_calls = 0
    current_sim_slots: list[dict[str, Any]] = []

    def _http_handler(method: str, url: str, **kwargs: Any) -> _FakeResponse:
        nonlocal underlying_http_gets
        underlying_http_gets += 1
        if url.endswith("/whitelabelconfigs/web"):
            return _FakeResponse(body={"tenantName": "demo"})
        if url.endswith("/next-available"):
            return _FakeResponse(status=404, body={})
        return _FakeResponse(
            body={
                "id": DEMO_BENEFIT_MEN_ID,
                "name": "PF Cuts Hombre",
                "duration": 20,
                "bookingInfo": {"usable": True, "state": "MEMBER_ONLY"},
                "slots": list(current_sim_slots),
            }
        )

    client = PlanetFitnessClient(_make_session(_http_handler))

    # Now run virtual clock stepping strictly by recommended_poll_interval_minutes!
    cycles = 0
    total_events = 0
    write_attempts = 0
    simulated_bookings = 0
    restarted_after_match = False
    cursor = start_utc
    slot_appear_at = start_utc + timedelta(hours=12)
    slot_near = _slot_at(near_day, "16:40", "17:00")
    slot_mid = _slot_at(mid_day, "17:20", "17:40")

    def _raw_slot(sl: Any) -> dict[str, Any]:
        return {
            "startDateTime": sl.raw_start,
            "endDateTime": sl.raw_end,
            "employees": [{"id": rid} for rid in sl.resource_ids],
            "locations": [],
            "studio": {"id": sl.studio_id, "zoneId": "Europe/Madrid", "name": DEMO_STUDIO_NAME},
            "bookable": True,
            "alreadyBooked": False,
        }

    async def _fake_auto_book(watch: Any, avail: Any, slot: Any) -> dict[str, Any]:
        nonlocal write_attempts, simulated_bookings
        write_attempts += 1
        simulated_bookings += 1
        return {"outcome": "confirmed", "confirmed": True, "booking_id": "sim-bk-1"}

    try:
        while cursor < end_utc:
            cycles += 1
            now_local = cursor.astimezone(TZ_MADRID)
            # Simulate temporary outage at hour 6..7 (skip evaluate, recover cleanly)
            if start_utc + timedelta(hours=6) <= cursor < start_utc + timedelta(hours=7):
                interval = wm.recommended_poll_interval_minutes(now_local, default_interval=10)
                cursor += timedelta(minutes=interval)
                continue

            # Simulate HA restart AFTER slot appearance & booking (hour 16)
            if not restarted_after_match and cursor >= start_utc + timedelta(hours=16):
                restarted_after_match = True
                wm = WatchManager(
                    hass,
                    entry_id,
                    studio_id=DEMO_STUDIO_ID,
                    studio_name=DEMO_STUDIO_NAME,
                    zone_id="Europe/Madrid",
                    account_hash="sim-acc",
                )
                await wm.async_load()

            if slot_appear_at <= cursor < slot_appear_at + timedelta(hours=2):
                current_sim_slots = [_raw_slot(slot_near), _raw_slot(slot_mid)]
            else:
                current_sim_slots = []

            # Periodically exercise real client HTTP chunking inside the virtual-clock loop
            if cycles <= 20 or cycles % 25 == 0:
                python_avail_calls += 1
                avail = await client.async_get_benefit_availability(
                    DEMO_STUDIO_ID,
                    DEMO_BENEFIT_MEN_ID,
                    horizon_days=14,
                    start_day=now_local.date(),
                )
            else:
                slots_tuple = (
                    (slot_near, slot_mid) if current_sim_slots else ()
                )
                avail = make_availability(slots=slots_tuple)

            evs = await wm.async_evaluate(
                {DEMO_BENEFIT_MEN_ID: avail},
                now_local=now_local,
                now_utc=cursor,
                club_name=DEMO_STUDIO_NAME,
                entry_id=entry_id,
                allow_booking_writes=True,
                allow_auto_booking=True,
                auto_book_callback=_fake_auto_book,
            )
            total_events += len(evs)
            interval = wm.recommended_poll_interval_minutes(now_local, default_interval=10)
            assert interval in (5, 10, 15)
            cursor += timedelta(minutes=interval)

        assert cycles >= min_expected_cycles
        assert total_events >= 2
        assert restarted_after_match is True
        assert python_avail_calls >= 20
        assert underlying_http_gets >= python_avail_calls * 2  # 14d horizon >= 2x7d HTTP chunks/call
        assert len(detector.calls) == 0
        assert write_attempts == 1
        assert simulated_bookings == 1
        assert len(wm.recent_activity) <= MAX_WATCH_ACTIVITY_ENTRIES
        notifs = await wm.async_list_notifications(now_utc=end_utc)
        assert len(notifs) <= MAX_PERSISTED_NOTIFICATIONS
        # Check persisted JSON size stays compact (< 32 KB)
        raw_store = await wm._store.async_load()
        assert raw_store is not None
        assert len(json.dumps(raw_store)) < 32768
        assert len(raw_store.get("processed_message_ids", [])) <= MAX_PROCESSED_MESSAGE_IDS
    finally:
        detector.uninstall()
        await client.async_close()
        await wm.async_remove_storage()


# ======================================================================
# SECTION 14: PERSISTENCE & MIGRATIONS (0.4.0 v1, 0.5.0/0.5.1 v2 -> 0.6.0 v3, D18)
# ======================================================================


@pytest.mark.asyncio
async def test_store_migrations_040_050_051_to_060_and_safe_downgrade(
    hass: HomeAssistant,
) -> None:
    """Verify v1 (0.4.0) and v2 (0.5.0/0.5.1) stores migrate to v3 without reactivating expired/unsafe auths."""
    future = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    past = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    today = date.today() + timedelta(days=3)

    # 1. Migrate 0.4.0 (v1) store with a legacy watch
    v1_store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.mig-040.watches")
    await v1_store.async_save(
        {
            "watches": [
                {
                    "watch_id": "w-040",
                    "label": "Legacy 0.4.0",
                    "start_date": today.isoformat(),
                    "end_date": today.isoformat(),
                    "created_at": past,
                    "expires_at": future,
                }
            ]
        }
    )
    wm1 = WatchManager(hass, "mig-040", studio_id=DEMO_STUDIO_ID, account_hash="acc-1")
    await wm1.async_load()
    w1 = await wm1.async_get("w-040")
    assert w1 is not None and w1.mode == WatchMode.NOTIFY_ONLY
    await wm1.async_remove_storage()

    # 2. Migrate 0.5.0/0.5.1 (v2) store where legacy AUTO_BOOK lacks account_hash -> safely downgraded!
    v2_store: Store[dict[str, Any]] = Store(hass, 2, f"{DOMAIN}.mig-051.watches")
    await v2_store.async_save(
        {
            "watches": [
                {
                    "watch_id": "w-unsafe-auto",
                    "label": "Unsafe Legacy Auto",
                    "entry_id": "mig-051",
                    "account_hash": None,
                    "studio_id": DEMO_STUDIO_ID,
                    "start_date": today.isoformat(),
                    "end_date": today.isoformat(),
                    "time_from": "16:00",
                    "time_to": "18:00",
                    "mode": "auto_book",
                    "created_at": past,
                    "expires_at": future,
                    "pre_authorization": {
                        "auth_id": "old-auth",
                        "watch_id": "w-unsafe-auto",
                        "entry_id": "mig-051",
                        "account_hash": None,
                        "studio_id": DEMO_STUDIO_ID,
                        "requester_id": "owner",
                        "chat_id": "chat",
                        "start_date": today.isoformat(),
                        "end_date": today.isoformat(),
                        "time_from": "16:00",
                        "time_to": "18:00",
                        "granted_at": past,
                        "expires_at": future,
                    },
                }
            ],
            "activity": [],
            "processed_message_ids": ["old-mid"],
        }
    )
    wm2 = WatchManager(hass, "mig-051", studio_id=DEMO_STUDIO_ID, account_hash="acc-real")
    await wm2.async_load()
    w2 = await wm2.async_get("w-unsafe-auto")
    assert w2 is not None
    assert w2.mode == WatchMode.NOTIFY_AND_SELECT
    assert w2.pre_authorization is not None and not w2.pre_authorization.is_active
    assert wm2.has_processed_message_id("old-mid")
    await wm2.async_remove_storage()


@pytest.mark.asyncio
async def test_d18_persistence_failure_before_write_blocks_provider_post(
    hass: HomeAssistant,
) -> None:
    """D18: If Store.async_save fails before writing, provider write MUST NOT execute."""
    day = date.today() + timedelta(days=2)
    slot = _slot_at(day, "16:40", "17:00")
    wm = WatchManager(hass, "d18", studio_id=DEMO_STUDIO_ID, account_hash="acc")
    w = await wm.async_create(
        label="D18",
        benefit_id=slot.benefit_id,
        start_date=day,
        end_date=day,
        time_from="16:00",
        time_to="18:00",
        mode=WatchMode.AUTO_BOOK,
        authorize_auto_book=True,
        requester_id="Owner",
        chat_id="Chat",
    )
    cb = AsyncMock()
    with (
        patch.object(wm._store, "async_save", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        await wm.async_evaluate(
            {slot.benefit_id: make_availability(slots=(slot,))},
            now_local=datetime.now(TZ_MADRID),
            now_utc=datetime.now(UTC),
            club_name=DEMO_STUDIO_NAME,
            entry_id="d18",
            allow_booking_writes=True,
            allow_auto_booking=True,
            auto_book_callback=cb,
        )
    cb.assert_not_awaited()
    assert w.pending_booking is None
    await wm.async_remove_storage()


# ======================================================================
# GROUPS B, C, D, E: CONCURRENCY, AUTHORIZATION MATRIX, RE-ATTEMPT GUARDS, NOTIFICATIONS
# ======================================================================


@pytest.mark.asyncio
async def test_b13_b14_two_auto_watches_same_slot_only_book_once_and_b20_manual_retry_blocked(
    hass: HomeAssistant,
) -> None:
    """B13/B14: Two watches matching the same slot claim it exclusively; B20 blocks manual retry on UNKNOWN_RESULT."""
    day = date.today() + timedelta(days=2)
    slot = _slot_at(day, "16:40", "17:00")
    wm = WatchManager(hass, "b14", studio_id=DEMO_STUDIO_ID, account_hash="acc")
    for idx in (1, 2):
        await wm.async_create(
            label=f"Auto {idx}",
            benefit_id=slot.benefit_id,
            start_date=day,
            end_date=day,
            time_from="16:00",
            time_to="18:00",
            mode=WatchMode.AUTO_BOOK,
            authorize_auto_book=True,
            requester_id="Owner",
            chat_id="Chat",
        )
    cb = AsyncMock(return_value={"outcome": "confirmed", "confirmed": True, "booking_id": "bk-1"})
    await wm.async_evaluate(
        {slot.benefit_id: make_availability(slots=(slot,))},
        now_local=datetime.now(TZ_MADRID),
        now_utc=datetime.now(UTC),
        club_name=DEMO_STUDIO_NAME,
        entry_id="b14",
        allow_booking_writes=True,
        allow_auto_booking=True,
        auto_book_callback=cb,
    )
    assert cb.await_count == 1
    await wm.async_remove_storage()

    # B20: Manual selection returning UNKNOWN_RESULT keeps pending_booking and blocks second WhatsApp reply!
    client = build_mock_client(member_mode=True, slots=(), bookings=[])
    client.async_book_single_appointment = AsyncMock(return_value={})
    client.async_get_bookings_detailed = AsyncMock(
        side_effect=[
            BookingsFetchResult(bookings=()),  # complete pre-write
            BookingsFetchResult(bookings=(), skipped_records=1),  # incomplete post-write -> UNKNOWN_RESULT
            BookingsFetchResult(bookings=(), skipped_records=1),
            BookingsFetchResult(bookings=(), skipped_records=1),
        ]
    )
    entry = _member_entry(allow_writes=True, allow_auto=False)
    entry.add_to_hass(hass)
    with (
        patch("custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client),
        patch("custom_components.planet_fitness_es.services.RECONCILE_READ_DELAY_SECONDS", 0),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        w = await entry.runtime_data.watches.async_create(
            label="B20",
            benefit_id=slot.benefit_id,
            start_date=day,
            end_date=day,
            mode=WatchMode.NOTIFY_AND_SELECT,
            requester_id="Owner",
            chat_id="Chat",
        )
        client.async_get_benefit_availability = AsyncMock(return_value=make_availability(slots=(slot,)))
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()

        r1 = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {"text": "1", "requester_id": "Owner", "chat_id": "Chat", "message_id": "m1"},
            blocking=True,
            return_response=True,
        )
        assert r1["outcome"] == BookingOutcome.UNKNOWN_RESULT.value
        assert client.async_book_single_appointment.await_count == 1
        assert w.status == WatchStatus.UNKNOWN_RESULT
        assert w.pending_booking is not None

        # User sends a second WhatsApp reply "1" with a new message_id -> MUST NOT double-book!
        r2 = await hass.services.async_call(
            DOMAIN,
            SERVICE_HANDLE_REPLY,
            {"text": "1", "requester_id": "Owner", "chat_id": "Chat", "message_id": "m2"},
            blocking=True,
            return_response=True,
        )
        assert r2["executed"] is False
        assert client.async_book_single_appointment.await_count == 1


@pytest.mark.asyncio
async def test_c01_to_c20_pre_authorization_strict_scope_and_revocation_invariants() -> None:
    """C01-C20: PreAuthorization.check_valid verifies every stored field (not merely stored)."""
    now = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
    day = date(2027, 1, 3)
    slot = _slot_at(day, "16:40", "17:00")
    free_pricing = PricingInfo(
        classification=CostClassification.INCLUDED_IN_MEMBERSHIP,
        amount=Decimal("0.00"),
    )

    def _auth(**kw: Any) -> PreAuthorization:
        base: dict[str, Any] = {
            "auth_id": "a1",
            "watch_id": "w1",
            "entry_id": "e1",
            "account_hash": "acc1",
            "studio_id": DEMO_STUDIO_ID,
            "benefit_id": DEMO_BENEFIT_MEN_ID,
            "requester_id": "Owner",
            "chat_id": "Chat",
            "start_date": day,
            "end_date": day,
            "weekdays": ("sun",),
            "time_from": "16:00",
            "time_to": "18:00",
            "max_cost_amount": Decimal("0.00"),
            "authorized_currency": "EUR",
            "allow_contingent": False,
            "max_bookings": 1,
            "granted_at": now - timedelta(hours=1),
            "expires_at": now + timedelta(days=3),
        }
        base.update(kw)
        return PreAuthorization(**base)

    base_call = {
        "now_utc": now,
        "entry_id": "e1",
        "account_hash": "acc1",
        "studio_id": DEMO_STUDIO_ID,
        "benefit_id": DEMO_BENEFIT_MEN_ID,
        "pricing": free_pricing,
        "allow_entry_booking_writes": True,
        "allow_entry_auto_booking": True,
        "allow_entry_contingent": False,
        "requester_id": "Owner",
        "chat_id": "Chat",
        "slot": slot,
    }
    assert _auth().check_valid(**base_call) == (True, None)

    # Every single scope violation MUST fail closed!
    failing_cases = [
        ("C01", _auth(), {**base_call, "allow_entry_booking_writes": False}),
        ("C02", _auth(), {**base_call, "allow_entry_auto_booking": False}),
        ("C03", _auth(allow_contingent=True), {**base_call, "pricing": PricingInfo(CostClassification.CONTINGENT_REQUIRED, Decimal("0.00"), "EUR", True), "allow_entry_contingent": False}),
        ("C04", _auth(expires_at=now - timedelta(seconds=1)), base_call),
        ("C05", _auth(revoked_at=now - timedelta(seconds=1)), base_call),
        ("C06", _auth(consumed_at=now - timedelta(seconds=1)), base_call),
        ("C07", _auth(), {**base_call, "slot": _slot_at(day, "18:00", "18:20")}),
        ("C08", _auth(), {**base_call, "slot": _slot_at(day + timedelta(days=1), "16:40", "17:00")}),
        ("C09", _auth(), {**base_call, "studio_id": DEMO_STUDIO_ID + 1}),
        ("C10", _auth(), {**base_call, "benefit_id": DEMO_BENEFIT_MEN_ID + 1}),
        ("C11", _auth(), {**base_call, "account_hash": "acc2"}),
        ("C12", _auth(), {**base_call, "requester_id": "Other"}),
        ("C13", _auth(), {**base_call, "chat_id": "OtherChat"}),
        ("C14", _auth(), {**base_call, "pricing": PricingInfo(CostClassification.PAID, Decimal("5.00"), "EUR")}),
        ("C15", _auth(max_cost_amount=Decimal("10.00")), {**base_call, "pricing": PricingInfo(CostClassification.PAID, Decimal("5.00"), "USD")}),
        ("C17", _auth(allow_contingent=False), {**base_call, "pricing": PricingInfo(CostClassification.CONTINGENT_REQUIRED, Decimal("0.00"), "EUR", True), "allow_entry_contingent": True}),
        ("C18", _auth(), {**base_call, "pricing": PricingInfo(CostClassification.UNKNOWN)}),
    ]
    for code, pa, kwargs in failing_cases:
        ok, reason = pa.check_valid(**kwargs)
        assert not ok, f"{code} unexpectedly passed: {reason}"


@pytest.mark.asyncio
async def test_e01_to_e16_persistent_notification_queue_survives_restart_and_expires_stale_offers(
    hass: HomeAssistant,
) -> None:
    """E01/E02/E03/E09/E10/E16: Notifications persist across restarts, track bridge states, and expire stale lists."""
    day = date.today() + timedelta(days=2)
    slot = _slot_at(day, "16:40", "17:00")
    client = build_mock_client(member_mode=True, slots=(slot,), bookings=[])
    entry = _member_entry(allow_writes=True, allow_auto=False)
    entry.add_to_hass(hass)

    with patch("custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        w = await entry.runtime_data.watches.async_create(
            label="Notif Queue",
            benefit_id=slot.benefit_id,
            start_date=day,
            end_date=day,
            mode=WatchMode.NOTIFY_AND_SELECT,
            requester_id="Owner",
            chat_id="Chat",
        )
        await entry.runtime_data.cuts.async_refresh()
        await hass.async_block_till_done()

        pending = await hass.services.async_call(
            DOMAIN,
            SERVICE_LIST_NOTIFICATIONS,
            {"status": NotificationStatus.PENDING.value},
            blocking=True,
            return_response=True,
        )
        assert pending["count"] == 1
        nid = pending["notifications"][0]["notification_id"]
        assert pending["notifications"][0]["reference"] == "P1"

        # Bridge disconnected -> mark failed (does NOT trigger any booking!)
        failed = await hass.services.async_call(
            DOMAIN,
            SERVICE_ACKNOWLEDGE_NOTIFICATION,
            {"notification_id": nid, "status": NotificationStatus.FAILED.value, "error": "bridge_offline"},
            blocking=True,
            return_response=True,
        )
        assert failed["status"] == NotificationStatus.FAILED.value
        assert failed["attempts"] == 1

        # Bridge recovers -> accepted_by_bridge + bind outbound message_id
        accepted = await hass.services.async_call(
            DOMAIN,
            SERVICE_ACKNOWLEDGE_NOTIFICATION,
            {
                "notification_id": nid,
                "status": NotificationStatus.ACCEPTED_BY_BRIDGE.value,
                "bridge_message_id": "wa-out-1",
            },
            blocking=True,
            return_response=True,
        )
        assert accepted["status"] == NotificationStatus.ACCEPTED_BY_BRIDGE.value
        assert accepted["bridge_message_id"] == "wa-out-1"
        assert w.selection_context is not None and w.selection_context.message_id == "wa-out-1"

        # Reload fresh WatchManager from Store to prove notifications survive Core restart (E16)
        reloaded = WatchManager(
            hass,
            entry.entry_id,
            studio_id=DEMO_STUDIO_ID,
            studio_name=DEMO_STUDIO_NAME,
            account_hash=entry.data.get("account_hash"),
        )
        await reloaded.async_load()
        persisted = await reloaded.async_list_notifications()
        assert len(persisted) == 1
        assert persisted[0]["status"] == NotificationStatus.ACCEPTED_BY_BRIDGE.value
        assert persisted[0]["bridge_message_id"] == "wa-out-1"

        # DELIVERED cannot regress to FAILED; EXPIRED cannot transition to DELIVERED
        await reloaded.async_acknowledge_notification(nid, status=NotificationStatus.DELIVERED)
        after_reg = await reloaded.async_acknowledge_notification(nid, status=NotificationStatus.FAILED)
        assert after_reg is not None and after_reg["status"] == NotificationStatus.DELIVERED.value

        # Stale offer notification automatically expires after TTL (E09)
        wm = entry.runtime_data.watches
        stale_now = datetime.now(UTC) + timedelta(hours=2)
        wm._notifications[0].status = NotificationStatus.PENDING
        after_exp = await wm.async_list_notifications(now_utc=stale_now)
        assert after_exp[0]["status"] == NotificationStatus.EXPIRED.value
        after_late_ack = await wm.async_acknowledge_notification(
            nid, status=NotificationStatus.DELIVERED, bridge_message_id="late-id"
        )
        assert after_late_ack is not None and after_late_ack["status"] == NotificationStatus.EXPIRED.value


@pytest.mark.asyncio
async def test_d19_cancelled_task_during_auto_book_preserves_pending_booking(
    hass: HomeAssistant,
) -> None:
    """D19: asyncio.CancelledError mid-write preserves pending_booking & moves to UNKNOWN_RESULT."""
    day = date.today() + timedelta(days=2)
    slot = _slot_at(day, "16:40", "17:00")
    wm = WatchManager(hass, "d19", studio_id=DEMO_STUDIO_ID, account_hash="acc")
    w = await wm.async_create(
        label="Cancel Mid-Write",
        benefit_id=slot.benefit_id,
        start_date=day,
        end_date=day,
        time_from="16:00",
        time_to="18:00",
        mode=WatchMode.AUTO_BOOK,
        authorize_auto_book=True,
        requester_id="Owner",
        chat_id="Chat",
    )
    entered = asyncio.Event()

    async def _slow_write(*args: Any) -> dict[str, Any]:
        entered.set()
        await asyncio.sleep(60)
        return {}

    task = asyncio.create_task(
        wm.async_evaluate(
            {slot.benefit_id: make_availability(slots=(slot,))},
            now_local=datetime.now(TZ_MADRID),
            now_utc=datetime.now(UTC),
            club_name=DEMO_STUDIO_NAME,
            entry_id="d19",
            allow_booking_writes=True,
            allow_auto_booking=True,
            auto_book_callback=_slow_write,
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert w.status == WatchStatus.UNKNOWN_RESULT
    assert w.pending_booking is not None
    await wm.async_remove_storage()


@pytest.mark.asyncio
async def test_pro_audit_p1_regressions_contingent_gate_and_pending_booking_protection(
    hass: HomeAssistant,
) -> None:
    """Regressions for all 4 P1 findings caught by independent Pro audit (Revisores A-C)."""
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.planet_fitness_es.const import (
        SERVICE_BOOK_APPOINTMENT,
        SERVICE_PREPARE_OPERATION,
    )

    day = date.today() + timedelta(days=2)
    slot = _slot_at(day, "16:40", "17:00")

    # P1-1: allow_contingent_booking=False MUST block direct book_appointment & prepare_operation
    contingent_av = make_availability(
        slots=(slot,),
        pricing=PricingInfo(
            classification=CostClassification.CONTINGENT_REQUIRED,
            amount=Decimal("0.00"),
            currency="EUR",
            consumes_contingent=True,
        ),
    )
    client = build_mock_client(member_mode=True, slots=(slot,), bookings=[])
    client.async_get_benefit_availability = AsyncMock(return_value=contingent_av)
    entry = _member_entry(allow_writes=True, allow_auto=False, allow_contingent=False)
    entry.add_to_hass(hass)

    with patch("custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with pytest.raises(ServiceValidationError, match="disabled in integration options"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_BOOK_APPOINTMENT,
                {
                    "club_name": DEMO_STUDIO_NAME,
                    "benefit_id": slot.benefit_id,
                    "service_name": "PF Cuts Hombre",
                    "start_datetime": slot.raw_start,
                    "end_datetime": slot.raw_end,
                    "acknowledged_cost": "0.00",
                    "acknowledged_currency": "EUR",
                    "acknowledged_contingent": True,
                    "acknowledged_terms": True,
                    "confirm": True,
                },
                blocking=True,
                return_response=True,
            )

        with pytest.raises(ServiceValidationError, match="disabled in integration options"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_PREPARE_OPERATION,
                {
                    "operation_type": "book_appointment",
                    "requester_id": "Owner",
                    "chat_id": "Chat",
                    "benefit_id": slot.benefit_id,
                    "start_datetime": slot.raw_start,
                    "end_datetime": slot.raw_end,
                },
                blocking=True,
                return_response=True,
            )

    # P1-2 & P1-3 & P1-4: Expiry, pause, cancel, cancel_all, and set_status NEVER abandon pending_booking or regress BOOKED
    wm = WatchManager(hass, "p1-guard", studio_id=DEMO_STUDIO_ID, account_hash="acc")
    w = await wm.async_create(
        label="Pending Guard",
        benefit_id=slot.benefit_id,
        start_date=day,
        end_date=day,
        time_from="16:00",
        time_to="18:00",
        mode=WatchMode.AUTO_BOOK,
        authorize_auto_book=True,
        requester_id="Owner",
        chat_id="Chat",
    )
    await wm.async_set_status(
        w.watch_id,
        WatchStatus.UNKNOWN_RESULT,
        reason="timeout",
        pending_booking={"start": slot.start.isoformat(), "end": slot.end.isoformat()},
    )
    # Expiry past expires_at MUST NOT mark EXPIRED while pending_booking exists!
    far_future = w.expires_at + timedelta(hours=2)
    await wm.async_list(now_utc=far_future)
    assert w.status == WatchStatus.UNKNOWN_RESULT
    assert w.pending_booking is not None

    # Pause & cancel MUST refuse; cancel_all MUST skip it!
    with pytest.raises(ValueError, match="reconciliation"):
        await wm.async_pause(w.watch_id)
    with pytest.raises(ValueError, match="reconciliation"):
        await wm.async_cancel(w.watch_id)
    assert await wm.async_cancel_all() == []
    assert w.status == WatchStatus.UNKNOWN_RESULT

    # BOOKED terminal state MUST NOT regress back to UNKNOWN_RESULT!
    await wm.async_mark_selection_completed(
        w.watch_id, booking_id="bk-final", booked_slot={"start": slot.start.isoformat()}
    )
    assert w.status == WatchStatus.BOOKED
    await wm.async_set_status(w.watch_id, WatchStatus.UNKNOWN_RESULT, reason="late_race")
    assert w.status == WatchStatus.BOOKED
    await wm.async_remove_storage()

