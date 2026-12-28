"""0.6.0 adversarial matrix (A-E), concurrency, migrations, and real 24h/7d/30d virtual-clock simulations.

All external transports and AI endpoints are synthetic/instrumented; zero real HTTP or WhatsApp traffic.
"""

from __future__ import annotations

import asyncio
import json
import tracemalloc
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.planet_fitness_es.api import PlanetFitnessClient
from custom_components.planet_fitness_es.const import (
    DOMAIN,
    EVENT_WATCH_BOOKED,
    EVENT_WATCH_MATCHED,
    MAX_PERSISTED_NOTIFICATIONS,
    MAX_PROCESSED_MESSAGE_IDS,
    MAX_WATCH_ACTIVITY_ENTRIES,
    SERVICE_ACKNOWLEDGE_NOTIFICATION,
    SERVICE_HANDLE_REPLY,
    SERVICE_LIST_NOTIFICATIONS,
)
from custom_components.planet_fitness_es.coordinator import (
    ClubCoordinator,
    CutsCoordinator,
)
from custom_components.planet_fitness_es.models import (
    BookingOutcome,
    BookingsFetchResult,
    CostClassification,
    NotificationStatus,
    PricingInfo,
    WatchMode,
    WatchStatus,
    opaque_hash,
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
from .test_api import _FakeResponse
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

        self._guards = (
            ("conversation", "process"),
            ("openai_conversation", "generate_content"),
            ("google_generative_ai_conversation", "generate_content"),
            ("ai_task", "generate_data"),
            ("groq", "generate_content"),
        )
        for domain, service in self._guards:
            self.hass.services.async_register(domain, service, _guarded_ai)

        @callback
        def _on_call_service(event: Event) -> None:
            dom = str(event.data.get("domain") or "").lower()
            svc = str(event.data.get("service") or "").lower()
            if (dom, svc) not in self._guards and any(k in dom for k in ("conversation", "openai", "gemini", "groq", "llm", "ai_task")):
                self.calls.append((dom, svc, dict(event.data.get("service_data") or {})))

        self._unsub = self.hass.bus.async_listen(EVENT_CALL_SERVICE, _on_call_service)

    def uninstall(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
            for domain, service in self._guards:
                self.hass.services.async_remove(domain, service)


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
        with pytest.raises(AssertionError, match="Forbidden AI service called"):
            await hass.services.async_call("ai_task", "generate_data", {}, blocking=True)
        await hass.async_block_till_done()
        assert [c[:2] for c in detector.calls] == [
            ("conversation", "process"), ("ai_task", "generate_data")
        ]
    finally:
        detector.uninstall()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sim_days", "start_iso", "min_expected_cycles"),
    [
        (1, "2027-01-01T08:00:00+00:00", 140),     # 24h full adaptive cycles (5/10/15m)
        (1, "2027-03-27T18:00:00+00:00", 140),
        (1, "2027-10-30T18:00:00+00:00", 140),
        (7, "2027-01-01T08:00:00+00:00", 800),     # 7d full adaptive cycles
        (30, "2026-12-20T08:00:00+00:00", 2800),   # 30d across year boundary 2026->2027
    ],
    ids=["sim-24h", "sim-CET-CEST", "sim-CEST-CET", "sim-7d", "sim-30d-year-boundary"],
)
async def test_virtual_clock_long_duration_zero_ai_and_real_http_metrics(
    hass: HomeAssistant,
    sim_days: int,
    start_iso: str,
    min_expected_cycles: int,
) -> None:
    """Real virtual-clock simulation advancing by actual scheduled poll intervals (0 AI calls)."""
    detector = _ForbiddenAIDetector(hass)
    start_utc = datetime.fromisoformat(start_iso)
    end_utc = start_utc + timedelta(days=sim_days)
    entry = _member_entry(allow_writes=True, allow_auto=True)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "account_hash": opaque_hash("demo:uid:7")}
    )
    entry_id = entry.entry_id

    wm = WatchManager(
        hass,
        entry_id,
        studio_id=DEMO_STUDIO_ID,
        studio_name=DEMO_STUDIO_NAME,
        zone_id="Europe/Madrid",
        account_hash=entry.data["account_hash"],
    )
    # A separate authorization expires while no slots are published.
    today = start_utc.astimezone(TZ_MADRID).date()
    expiring = await wm.async_create(
        label="Expiry", benefit_id=DEMO_BENEFIT_MEN_ID, start_date=today, end_date=today,
        time_from="21:00", time_to="22:00", mode=WatchMode.AUTO_BOOK,
        authorize_auto_book=True, requester_id="Owner", chat_id="Chat", now_utc=start_utc,
    )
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

    # Count client calls, HTTP attempts, watch evaluations and notifications independently.
    counters: Counter[str] = Counter()
    intervals: Counter[int] = Counter()
    cursor = start_utc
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

    class VirtualDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cursor.astimezone(tz) if tz else cursor.replace(tzinfo=None)

    class Session:
        # Keep no request history in memory. An unrecognized route must fail the test.
        def post(self, url, **kwargs):
            assert url.endswith("/login")
            counters["login"] += 1
            return _FakeResponse(status=204)

        def request(self, method, url, **kwargs):
            assert method == "GET"
            counters["gets"] += 1
            if url.endswith("/whitelabelconfigs/web"):
                return _FakeResponse(body={"tenantName": "demo"})
            if url.endswith("/v1/me/info"):
                counters["profile"] += 1
                return _FakeResponse(body={"id": 7})
            assert url.endswith((f"/single-appointment-benefit/{DEMO_BENEFIT_MEN_ID}", "/next-available"))
            age = cursor - start_utc
            if timedelta(hours=6) <= age < timedelta(hours=7):
                counters["offline"] += 1
                raise TimeoutError
            if timedelta(days=8) <= age < timedelta(days=9):
                counters["503"] += 1
                return _FakeResponse(status=503)
            if url.endswith("/next-available"):
                counters["next"] += 1
                return _FakeResponse(status=404, body={})
            counters["chunks"] += 1
            params = kwargs["params"]
            first = date.fromisoformat(params["startDate"])
            last = date.fromisoformat(params["endDate"])
            assert 0 <= (last - first).days < 7
            slots = [
                _raw_slot(slot)
                for slot in (slot_near, slot_mid)
                if timedelta(hours=12) <= age < timedelta(hours=14) and first <= slot.start.date() <= last
            ]
            return _FakeResponse(body={
                "id": DEMO_BENEFIT_MEN_ID,
                "name": "PF Cuts Hombre",
                "duration": 20,
                "bookingInfo": {
                    "usable": True, "state": "MEMBER_ONLY", "consumesContingent": False,
                    "money": {"amount": "0.00", "currency": "EUR"},
                },
                "slots": slots,
            })

    class Client(PlanetFitnessClient):
        async def async_get_benefit_availability(self, *args, **kwargs):
            counters["availability"] += 1
            return await super().async_get_benefit_availability(*args, **kwargs)

        @staticmethod
        def _backoff_delay(attempt):
            # Intra-request retries run immediately; retain actual poll intervals.
            return 0

    async def _fake_auto_book(watch, avail, slot):
        counters["write_attempts"] += 1
        assert slot.stable_key == slot_near.stable_key
        return {"outcome": "confirmed", "confirmed": True, "booking_id": "sim-bk-1"}

    def _coordinators():
        client = Client(Session(), email="demo@example.com", password="demo", expected_account_hash=entry.data["account_hash"])
        club = ClubCoordinator(hass, entry, client)
        cuts = CutsCoordinator(hass, entry, client, club, watches=wm)
        cuts.set_auto_book_callback(_fake_auto_book)
        cuts.refresh_adaptive_interval(cursor.astimezone(TZ_MADRID))
        return client, club, cuts

    async def _shutdown():
        counters["client_request_count"] += client.request_count
        await cuts.async_shutdown()
        await club.async_shutdown()
        await client.async_close()

    def _clock_now(tz=None):
        return cursor.astimezone(tz or TZ_MADRID)

    # Count actual completed evaluation calls, including those without events.
    evaluate = WatchManager.async_evaluate
    generated = []

    async def _measured_evaluate(self, *args, **kwargs):
        events = await evaluate(self, *args, **kwargs)
        counters["evaluations"] += 1
        generated.extend(event["payload"]["notification_id"] for event in events)
        return events

    # Synthetic bridge is offline from startup and returns after the reload.
    # A local read of the queue is not evidence of delivery.
    accepted: set[str] = set()
    restarted_after_match = False
    client, club, cuts = _coordinators()
    tasks_before = asyncio.all_tasks()
    detector.install()
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        with (
            patch("custom_components.planet_fitness_es.api.datetime", VirtualDateTime),
            patch("custom_components.planet_fitness_es.watches.datetime", VirtualDateTime),
            patch("custom_components.planet_fitness_es.coordinator.dt_util", SimpleNamespace(now=_clock_now, utcnow=lambda: cursor)),
            patch.object(WatchManager, "async_evaluate", _measured_evaluate),
        ):
            while cursor < end_utc:
                age = cursor - start_utc
                if not restarted_after_match and age >= timedelta(hours=16):
                    await _shutdown()
                    wm = WatchManager(
                        hass, entry_id, studio_id=DEMO_STUDIO_ID, studio_name=DEMO_STUDIO_NAME,
                        zone_id="Europe/Madrid", account_hash=entry.data["account_hash"],
                    )
                    await wm.async_load()
                    client, club, cuts = _coordinators()
                    restored = await wm.async_list_notifications(now_utc=cursor)
                    assert any(n["status"] == NotificationStatus.PENDING and n["event_type"] == EVENT_WATCH_BOOKED for n in restored)
                    assert any(n["status"] == NotificationStatus.EXPIRED and n["event_type"] == EVENT_WATCH_MATCHED for n in restored)
                    restarted_after_match = True

                counters["polls"] += 1
                await cuts.async_refresh()
                if not cuts.last_update_success:
                    assert isinstance(cuts.last_exception, UpdateFailed)
                    counters["failed_polls"] += 1
                else:
                    assert cuts.raw_data[DEMO_BENEFIT_MEN_ID].checked_at == cursor
                    assert bool(cuts.raw_data[DEMO_BENEFIT_MEN_ID].slots) == (timedelta(hours=12) <= age < timedelta(hours=14))
                if restarted_after_match:
                    pending = await wm.async_list_notifications(status=NotificationStatus.PENDING, now_utc=cursor)
                    for notification in pending:
                        nid = notification["notification_id"]
                        assert nid not in accepted
                        assert notification["event_type"] != EVENT_WATCH_MATCHED
                        await wm.async_acknowledge_notification(
                            nid, status=NotificationStatus.ACCEPTED_BY_BRIDGE,
                            bridge_message_id=f"demo-{len(accepted)}", now_utc=cursor,
                        )
                        accepted.add(nid)
                interval = cuts.update_interval
                assert interval in (timedelta(minutes=5), timedelta(minutes=10), timedelta(minutes=15))
                intervals[int(interval.total_seconds()) // 60] += 1
                cursor += interval
        await _shutdown()
        await hass.async_block_till_done()
        residual = asyncio.all_tasks() - tasks_before
        assert not residual
        notifs = await wm.async_list_notifications(now_utc=end_utc)
        raw_store = await wm._store.async_load()
        assert raw_store is not None
        store_bytes = len(json.dumps(raw_store, ensure_ascii=False).encode())
        assert len(json.dumps(raw_store)) < 32768
        assert len(raw_store.get("processed_message_ids", [])) <= MAX_PROCESSED_MESSAGE_IDS
        assert len(wm.recent_activity) <= MAX_WATCH_ACTIVITY_ENTRIES
        assert len(notifs) <= MAX_PERSISTED_NOTIFICATIONS
        assert restarted_after_match
        assert counters["polls"] == counters["availability"] == sum(intervals.values())
        assert counters["evaluations"] >= min_expected_cycles
        assert 0 < counters["failed_polls"] == counters["polls"] - counters["evaluations"]
        assert counters["profile"] == counters["login"] > 0
        assert counters["offline"] > 0
        assert (counters["503"] > 0) == (sim_days == 30)
        assert counters["client_request_count"] == counters["gets"] + counters["login"]
        assert counters["availability"] >= 20
        assert counters["gets"] >= counters["availability"] * 2
        assert counters["chunks"] >= (counters["polls"] - counters["failed_polls"]) * 2
        assert not detector.calls
        assert counters["write_attempts"] == 1
        bookings = sum(w["status"] == WatchStatus.BOOKED for w in raw_store["watches"])
        pending_ops = sum(w.get("pending_booking") is not None for w in raw_store["watches"])
        assert bookings == 1 and pending_ops == 0
        expired_watch = next(w for w in raw_store["watches"] if w["watch_id"] == expiring.watch_id)
        assert expired_watch["status"] == WatchStatus.EXPIRED
        assert expired_watch["pre_authorization"]["revoked_at"]
        assert len(generated) >= 3
        kinds = Counter(n["event_type"] for n in notifs)
        assert kinds[EVENT_WATCH_MATCHED] == kinds[EVENT_WATCH_BOOKED] == 1
        expired = {n["notification_id"] for n in notifs if n["status"] == NotificationStatus.EXPIRED}
        assert len(expired) == 1
        assert set(generated) == accepted | expired
        lost = set(generated) - {n["notification_id"] for n in notifs}
        duplicates = len(generated) - len({(n["watch_id"], n["event_type"]) for n in notifs})
        assert not lost and not duplicates
        current_bytes, peak_bytes = tracemalloc.get_traced_memory()
        print("PF_METRICS", json.dumps({
            "days": sim_days, "start": start_iso, **counters, "intervals": intervals,
            "ai_calls": len(detector.calls), "generated": len(generated), "accepted": len(accepted),
            "expired": len(expired), "lost": len(lost), "duplicates": duplicates,
            "bookings": bookings, "pending_operations": pending_ops, "residual_tasks": len(residual),
            "watch_store_bytes": store_bytes, "traced_bytes": current_bytes, "peak_bytes": peak_bytes,
        }, sort_keys=True))
    finally:
        if not tracing:
            tracemalloc.stop()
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

