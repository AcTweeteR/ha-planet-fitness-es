"""Real watch selection and local replies with simulated memberships and zero HTTP."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.planet_fitness_es.const import (
    DOMAIN,
    SERVICE_HANDLE_REPLY,
    SERVICE_SELECT_WATCH_SLOT,
)
from custom_components.planet_fitness_es.models import WatchMode
from custom_components.planet_fitness_es.reply_parser import parse_user_reply
from custom_components.planet_fitness_es.watches import WatchManager

from .conftest import (
    DEMO_BENEFIT_MEN_ID,
    DEMO_STUDIO_ID,
    DEMO_STUDIO_NAME,
    build_mock_client,
    make_availability,
)
from .test_autonomous_050 import TZ_MADRID, _member_entry, _slot_at


@pytest.fixture
async def offers(hass):
    day = date.today() + timedelta(days=2)
    manager = WatchManager(
        hass, "entry", studio_id=DEMO_STUDIO_ID, studio_name=DEMO_STUDIO_NAME,
        account_hash="demo",
    )
    watch = await manager.async_create(
        label="Demo", benefit_id=DEMO_BENEFIT_MEN_ID,
        start_date=day, end_date=day + timedelta(days=1),
        mode=WatchMode.NOTIFY_AND_SELECT, requester_id="Owner", chat_id="Chat",
    )
    now = datetime.now(UTC)
    first = _slot_at(day, "16:40", "17:00")
    second = _slot_at(day, "17:20", "17:40")

    async def evaluate(*slots):
        return await manager.async_evaluate(
            {DEMO_BENEFIT_MEN_ID: make_availability(slots=slots)},
            now_local=now.astimezone(TZ_MADRID), now_utc=now,
            club_name=DEMO_STUDIO_NAME, entry_id="entry",
        )

    await evaluate(first)
    assert await manager.async_attach_message_id(watch.watch_id, "A")
    await evaluate(first, second)
    return manager, watch, now


@pytest.mark.parametrize(
    ("quoted", "expected"),
    [("A", ["16:40"]), ("unrelated", []), ("", []), (None, ["16:40", "17:20"])],
    ids=["A07-quoted-history", "A08-foreign", "A19-missing-quote", "A12-two-lists"],
)
async def test_exact_quote_only(offers, quoted, expected):
    manager, _, now = offers
    matches = await manager.async_find_open_selections(
        chat_id="Chat", quoted_message_id=quoted, now_utc=now
    )
    assert sorted(x.selection_context.options[0].local_time_label[:5] for x in matches) == expected


async def test_a17_restart_delayed_ack_and_binding(offers, hass):
    manager, watch, now = offers
    current = watch.selection_context
    old = watch.selection_history[0]
    assert not await manager.async_attach_message_id(watch.watch_id, "late")
    assert not await manager.async_attach_message_id(watch.watch_id, "A", context_id=current.context_id)
    assert not await manager.async_attach_message_id(watch.watch_id, "late", context_id=old.context_id)
    assert await manager.async_attach_message_id(watch.watch_id, "B", context_id=current.context_id)

    fresh = WatchManager(hass, "entry", studio_id=DEMO_STUDIO_ID, account_hash="demo")
    other = WatchManager(hass, "entry", studio_id=DEMO_STUDIO_ID, account_hash="another")
    for ctx in (current, old):
        for filters in ({"quoted_message_id": ctx.message_id}, {"reference": ctx.reference}):
            rows = await fresh.async_find_open_selections(chat_id="Chat", now_utc=now, **filters)
            assert [r.selection_context for r in rows] == [ctx]
            assert not await other.async_find_open_selections(chat_id="Chat", now_utc=now, **filters)
    assert not await fresh.async_find_open_selections(
        chat_id="Chat", now_utc=now, quoted_message_id="A", reference=current.reference
    )


@pytest.mark.parametrize("operation", ["pause", "cancel", "update", "expire"])
async def test_a09_a11_all_prior_contexts_go_stale(offers, operation):
    manager, watch, now = offers
    if operation == "update":
        await manager.async_update(watch.watch_id, time_from="16:00")
    elif operation == "expire":
        now = watch.selection_context.expires_at
    elif operation == "pause":
        await manager.async_pause(watch.watch_id)
    else:
        await manager.async_cancel(watch.watch_id)
    assert not await manager.async_find_open_selections(chat_id="Chat", now_utc=now)


@pytest.mark.parametrize(
    "text",
    [
        "Pon una alarma a las 16:40.", "Es la primera vez que voy.", "Somos dos.",
        "¿Vamos más tarde?", "Coge la segunda botella.", "No reserves la segunda.",
        "Creo que prefiero la primera, pero espera.", "Cancela la alarma.",
        "La segunda no.", "¿la segunda?", "P7 1 no", "P7 P8 2", "OK", "Vale",
    ],
)
def test_a15_a20_unrelated_or_negated(text):
    assert parse_user_reply(text).intent == "unknown"


@pytest.fixture
async def chat(hass):
    day = date.today() + timedelta(days=2)
    client = build_mock_client(member_mode=True, slots=(), bookings=[])
    client.async_book_single_appointment = AsyncMock(return_value={})
    entry = _member_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.planet_fitness_es.PlanetFitnessClient", return_value=client),
        patch("custom_components.planet_fitness_es.services.RECONCILE_READ_DELAY_SECONDS", 0),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        manager = entry.runtime_data.watches
        watch = await manager.async_create(
            label="Demo", benefit_id=DEMO_BENEFIT_MEN_ID,
            start_date=day, end_date=day + timedelta(days=1),
            mode=WatchMode.NOTIFY_AND_SELECT, requester_id="Owner", chat_id="Chat",
        )

        async def offer(*slots):
            client.async_get_benefit_availability = AsyncMock(return_value=make_availability(slots=slots))
            await entry.runtime_data.cuts.async_refresh()
            await hass.async_block_till_done()
            return watch.selection_context

        async def reply(text, **kwargs):
            return await hass.services.async_call(
                DOMAIN, SERVICE_HANDLE_REPLY,
                {"text": text, "requester_id": "Owner", "chat_id": "Chat", "message_id": "m", **kwargs},
                blocking=True, return_response=True,
            )

        yield watch, manager, offer, reply, client


async def test_a06_duplicate_hhmm_across_days(chat):
    w, _, offer, reply, client = chat
    ctx = await offer(_slot_at(w.start_date, "16:40", "17:00"), _slot_at(w.end_date, "16:40", "17:00"))
    assert ctx.option_by_hhmm("16:40") is None
    result = await reply("La de las 16:40.")
    assert result["action"] == "clarification_required"
    assert all(o.local_date_label in result["reply_message"] for o in ctx.options)
    client.async_book_single_appointment.assert_not_awaited()


async def test_a10_a18_changed_resource(chat):
    w, _, offer, reply, client = chat
    slot = _slot_at(w.start_date, "16:40", "17:00")
    await offer(slot)
    client.async_get_benefit_availability.return_value = make_availability(
        slots=(replace(slot, resource_ids=(202,)),)
    )
    result = await reply("1")
    assert result["executed"] is False
    client.async_book_single_appointment.assert_not_awaited()


@pytest.mark.parametrize("phrase", ["1", "La primera.", "Esa misma.", "Reserva la de las cinco."])
async def test_a01_a03_a04_a05_pinned_selection(chat, phrase):
    w, manager, offer, reply, client = chat
    first = _slot_at(w.start_date, "17:00", "17:20")
    second = _slot_at(w.start_date, "17:20", "17:40")
    original = await offer(first)
    assert await manager.async_attach_message_id(w.watch_id, "A")
    await offer(first, second)
    assert (await reply("1"))["action"] == "ambiguous_watch"
    for mid, extra in [
        ("foreign", {"quoted_message_id": "foreign", "watch_id": w.watch_id}),
        ("other", {"requester_id": "owner"}),
        ("chat", {"chat_id": "chat"}),
        ("conflict", {"quoted_message_id": "A", "text": "1"}),
    ]:
        if mid == "conflict":
            extra.pop("text")
            text = f"{w.selection_context.reference} 1"
        else:
            text = f"{original.reference} 1"
        assert not (await reply(text, message_id=mid, **extra))["executed"]
    client.async_book_single_appointment.assert_not_awaited()
    text = phrase if phrase == "1" else f"{original.reference} {phrase}"
    await reply(text, message_id="choice", **({"quoted_message_id": "A"} if phrase == "1" else {}))
    client.async_book_single_appointment.assert_awaited_once()
    assert client.async_book_single_appointment.await_args.kwargs["start_datetime"] == first.raw_start


async def test_a14_a16_racing_delivery(chat):
    w, _, offer, reply, client = chat
    await offer(_slot_at(w.start_date, "17:00", "17:20"))
    results = await asyncio.gather(reply("1"), reply("1"))
    assert sum(r["action"] == "duplicate_ignored" for r in results) == 1
    client.async_book_single_appointment.assert_awaited_once()


async def test_a02_no_implicit_direct_confirmation(chat, hass):
    w, _, offer, _, client = chat
    await offer(_slot_at(w.start_date, "17:00", "17:20"))
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, SERVICE_SELECT_WATCH_SLOT,
            {"watch_id": w.watch_id, "requester_id": "Owner", "chat_id": "Chat", "option_index": 1},
            blocking=True, return_response=True,
        )
    client.async_book_single_appointment.assert_not_awaited()
