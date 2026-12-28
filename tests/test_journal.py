"""Adversarial recovery and single-dispatch tests. All providers are fakes."""
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.planet_fitness_es.models import (
    BookingsFetchResult,
    BookingStatus,
    WatchMode,
    WatchStatus,
)
from custom_components.planet_fitness_es.watches import WatchManager

from .conftest import DEMO_STUDIO_ID, build_mock_client, make_availability, make_booking
from .test_autonomous_050 import _member_entry, _slot_at


async def scenario(hass):
    day = date.today() + timedelta(days=2)
    slot = _slot_at(day, "16:40", "17:00")
    manager = WatchManager(hass, "demo", studio_id=DEMO_STUDIO_ID, account_hash="member")
    watch = await manager.async_create(label="test", benefit_id=slot.benefit_id,
        start_date=day, end_date=day, time_from="16:00", time_to="18:00",
        requester_id="owner", chat_id="group", service_duration_minutes=20,
        mode=WatchMode.AUTO_BOOK, authorize_auto_book=True)
    return manager,watch,slot


def evidence(slot):
    return {
        "entry_id": "demo",
        "account_hash": "member",
        "studio_id": slot.studio_id,
        "benefit_id": slot.benefit_id,
        "resource_ids": list(slot.resource_ids),
        "item_type": "APPOINTMENT",
        "start": slot.start.isoformat(),
        "end": slot.end.isoformat(),
        "exclude_booking_ids": [],
        "title": "PF Cuts Hombre",
    }


@pytest.mark.parametrize("state", list(BookingStatus))
async def test_restart_explicit_only(hass,state):
    manager,w,slot=await scenario(hass)
    await manager.async_set_status(w.watch_id,WatchStatus.BOOKING_IN_PROGRESS,pending_booking=evidence(slot))
    b=make_booking(start=slot.start,end=slot.end,status=state.name,booking_status=state,resource_ids=slot.resource_ids)
    await manager.async_reconcile_in_progress(AsyncMock(return_value=BookingsFetchResult((b,))))
    assert (w.status==WatchStatus.BOOKED) == (state==BookingStatus.BOOKED)
    assert bool(w.pending_booking) == (state!=BookingStatus.BOOKED)
    if state in (BookingStatus.WAITING_LIST,BookingStatus.PENDING):
        assert w.finished_reason==state.value.lower()


async def test_post_error_three_polls(hass):
    manager,w,slot=await scenario(hass)
    cb=AsyncMock(side_effect=RuntimeError("post communication error"))
    for offset in (0,5,10):
        now=datetime.now(UTC)+timedelta(minutes=offset)
        await manager.async_evaluate({slot.benefit_id:make_availability(slots=(slot,))},
            now_local=now.astimezone(slot.start.tzinfo),now_utc=now,club_name="demo",entry_id="demo",
            allow_auto_booking=True,auto_book_callback=cb)
    assert cb.await_count==1
    assert w.pending_booking and w.status==WatchStatus.UNKNOWN_RESULT


@pytest.mark.parametrize(("master","auto"),[(False,False),(False,True),(True,False),(True,True)])
async def test_master_matrix(hass,master,auto):
    client=build_mock_client(member_mode=True, slots=(),bookings=[])
    entry=_member_entry(allow_writes=master,allow_auto=auto)
    entry.add_to_hass(hass)
    with patch("custom_components.planet_fitness_es.PlanetFitnessClient",return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert entry.runtime_data.allow_booking_writes == master
        assert entry.runtime_data.allow_auto_booking == (auto and master)
