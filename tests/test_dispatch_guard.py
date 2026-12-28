"""Single-dispatch boundary, real HA services and fake network."""
import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.planet_fitness_es.const import DOMAIN
from custom_components.planet_fitness_es.models import BookingsFetchResult, WatchStatus

from .conftest import DEMO_STUDIO_NAME, build_mock_client, make_booking
from .test_autonomous_050 import _member_entry, _slot_at
from .test_journal import evidence, scenario


@pytest.fixture
async def live_fake(hass):
    slot = _slot_at(date.today() + timedelta(days=2), "16:40", "17:00")
    fake = build_mock_client(member_mode=True, slots=(slot,), bookings=[])
    fake.async_book_single_appointment = AsyncMock(return_value={"id": 789})
    entry = _member_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.planet_fitness_es.PlanetFitnessClient",return_value=fake),
        patch("custom_components.planet_fitness_es.services.RECONCILE_READ_DELAY_SECONDS",0),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        async def submit():
            return await hass.services.async_call(DOMAIN,"book_appointment",{
                "club_name": DEMO_STUDIO_NAME,"service_name":"PF Cuts Hombre",
                "start_datetime":slot.raw_start,"end_datetime":slot.raw_end,
                "benefit_id":slot.benefit_id,"acknowledged_terms":True,
                "acknowledged_cost":"0.00","confirm":True,
            },blocking=True,return_response=True)
        yield entry,fake,slot,submit


async def test_empty_list_is_not_rejection(live_fake):
    _,fake,_,submit=live_fake
    result=await submit()
    assert result["outcome"]=="unknown_result"
    with pytest.raises(HomeAssistantError):
        await submit()
    assert fake.async_book_single_appointment.await_count==1


async def test_uncertain_id_survives_reload(live_fake, hass):
    entry, fake, _slot, submit = live_fake
    await submit()
    await hass.config_entries.async_reload(entry.entry_id)
    with pytest.raises(HomeAssistantError):
        await submit()
    assert fake.async_book_single_appointment.await_count == 1


async def test_unload_sets_closing_barrier(live_fake, hass):
    entry, _fake, _slot, _submit = live_fake
    watches = entry.runtime_data.watches
    assert watches.closing is False
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert watches.closing is True
    with pytest.raises(HomeAssistantError):
        watches.check_dispatch()


async def test_overlap_before_dispatch(live_fake):
    _,fake,slot,submit=live_fake
    fake.async_get_bookings=AsyncMock(return_value=[make_booking(
        start=slot.start-timedelta(minutes=2),end=slot.end,benefit_id=505)])
    with pytest.raises(HomeAssistantError):
        await submit()
    fake.async_book_single_appointment.assert_not_called()


async def test_store_silent_failure(live_fake):
    entry,fake,_,submit=live_fake
    with patch.object(entry.runtime_data.watches._store,"async_save",AsyncMock()),pytest.raises(HomeAssistantError):
        await submit()
    fake.async_book_single_appointment.assert_not_called()


async def test_concurrent_dispatch_and_cancellation(live_fake):
    _,fake,_,submit=live_fake
    entered=asyncio.Event()
    release=asyncio.Event()

    async def stalled(**kwargs):
        entered.set()
        await release.wait()

    fake.async_book_single_appointment.side_effect=stalled
    first=asyncio.create_task(submit())
    await asyncio.wait_for(entered.wait(),3)
    second=asyncio.create_task(submit())
    first.cancel()
    release.set()
    results=await asyncio.gather(first,second,return_exceptions=True)
    assert isinstance(results[1],HomeAssistantError)
    assert fake.async_book_single_appointment.await_count==1


async def test_pending_later_confirmed_without_new_write(hass):
    manager,w,slot=await scenario(hass)
    await manager.async_set_status(w.watch_id,WatchStatus.ACTION_REQUIRED,reason="pending",pending_booking=evidence(slot))
    b=make_booking(start=slot.start,end=slot.end,resource_ids=slot.resource_ids)
    await manager.async_reconcile_in_progress(AsyncMock(return_value=BookingsFetchResult((b,))))
    assert w.status==WatchStatus.BOOKED
