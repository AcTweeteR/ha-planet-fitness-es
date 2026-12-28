"""Persisted, bounded, auto-expiring temporary availability watches."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import (
    ALL_WEEKDAYS,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DOMAIN,
    MAX_ACTIVE_WATCHES,
)
from .models import AppointmentSlot, BenefitAvailability, SlotFilter

_WATCH_STORE_VERSION = 1


@dataclass
class TemporaryWatch:
    """One user-requested temporary search for PF Cuts availability."""

    watch_id: str
    label: str
    benefit_id: int | None
    start_date: date
    end_date: date
    weekdays: tuple[str, ...]
    time_from: str
    time_to: str
    before_next_booking: bool
    expires_at: datetime
    created_at: datetime
    requester_id: str | None = None
    chat_id: str | None = None
    notified_keys: set[str] = field(default_factory=set)

    @property
    def slot_filter(self) -> SlotFilter:
        return SlotFilter(
            weekdays=self.weekdays,
            time_from=self.time_from,
            time_to=self.time_to,
        )

    def matches_slot(
        self,
        slot: AppointmentSlot,
        *,
        next_booking_start: datetime | None = None,
    ) -> bool:
        if self.benefit_id is not None and slot.benefit_id != self.benefit_id:
            return False
        slot_day = slot.start.date()
        if slot_day < self.start_date or slot_day > self.end_date:
            return False
        if not self.slot_filter.matches(slot):
            return False
        return not (
            self.before_next_booking
            and next_booking_start is not None
            and slot.start >= next_booking_start
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "watch_id": self.watch_id,
            "label": self.label,
            "benefit_id": self.benefit_id,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "weekdays": list(self.weekdays),
            "time_from": self.time_from,
            "time_to": self.time_to,
            "before_next_booking": self.before_next_booking,
            "expires_at": self.expires_at.isoformat(),
            "created_at": self.created_at.isoformat(),
            "requester_id": self.requester_id,
            "chat_id": self.chat_id,
            "notified_count": len(self.notified_keys),
        }

    def to_storage(self) -> dict[str, Any]:
        data = self.as_dict()
        data.pop("notified_count", None)
        data["notified_keys"] = sorted(self.notified_keys)[-500:]
        return data

    @classmethod
    def from_storage(cls, raw: dict[str, Any]) -> TemporaryWatch | None:
        try:
            return cls(
                watch_id=str(raw["watch_id"]),
                label=str(raw.get("label") or "Búsqueda temporal"),
                benefit_id=(
                    int(raw["benefit_id"])
                    if raw.get("benefit_id") is not None
                    else None
                ),
                start_date=date.fromisoformat(str(raw["start_date"])),
                end_date=date.fromisoformat(str(raw["end_date"])),
                weekdays=tuple(
                    d
                    for d in (raw.get("weekdays") or ALL_WEEKDAYS)
                    if d in ALL_WEEKDAYS
                )
                or ALL_WEEKDAYS,
                time_from=str(raw.get("time_from") or DEFAULT_CUTS_TIME_FROM),
                time_to=str(raw.get("time_to") or DEFAULT_CUTS_TIME_TO),
                before_next_booking=bool(raw.get("before_next_booking", False)),
                expires_at=datetime.fromisoformat(str(raw["expires_at"])),
                created_at=datetime.fromisoformat(str(raw["created_at"])),
                requester_id=raw.get("requester_id"),
                chat_id=raw.get("chat_id"),
                notified_keys={str(k) for k in raw.get("notified_keys") or []},
            )
        except (KeyError, ValueError, TypeError):
            return None


class WatchManager:
    """Concurrency-safe manager for temporary auto-expiring availability watches."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass, _WATCH_STORE_VERSION, f"{DOMAIN}.{entry_id}.watches"
        )
        self._lock = asyncio.Lock()
        self._loaded = False
        self._watches: dict[str, TemporaryWatch] = {}

    async def async_load(self) -> None:
        if self._loaded:
            return
        raw = await self._store.async_load()
        if isinstance(raw, dict) and isinstance(raw.get("watches"), list):
            for item in raw["watches"]:
                if isinstance(item, dict):
                    w = TemporaryWatch.from_storage(item)
                    if w is not None:
                        self._watches[w.watch_id] = w
        self._loaded = True

    async def _async_save(self) -> None:
        await self._store.async_save(
            {"watches": [w.to_storage() for w in self._watches.values()]}
        )

    async def async_remove_storage(self) -> None:
        async with self._lock:
            self._watches.clear()
            await self._store.async_remove()

    def _prune_expired(self, now_utc: datetime) -> bool:
        expired = [wid for wid, w in self._watches.items() if w.expires_at <= now_utc]
        for wid in expired:
            self._watches.pop(wid, None)
        return bool(expired)

    async def async_list(
        self, *, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            if self._prune_expired(ts):
                await self._async_save()
            return [
                w.as_dict()
                for w in sorted(self._watches.values(), key=lambda x: x.created_at)
            ]

    async def async_create(
        self,
        *,
        label: str,
        benefit_id: int | None,
        start_date: date,
        end_date: date,
        weekdays: tuple[str, ...] = ALL_WEEKDAYS,
        time_from: str = DEFAULT_CUTS_TIME_FROM,
        time_to: str = DEFAULT_CUTS_TIME_TO,
        before_next_booking: bool = False,
        ttl_hours: int = 72,
        requester_id: str | None = None,
        chat_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> TemporaryWatch:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            self._prune_expired(ts)
            if len(self._watches) >= MAX_ACTIVE_WATCHES:
                raise ValueError(
                    f"Maximum of {MAX_ACTIVE_WATCHES} active temporary watches reached"
                )
            bounded_hours = max(1, min(int(ttl_hours), 24 * 28))
            end_cap = datetime.combine(
                end_date + timedelta(days=1), datetime.min.time(), tzinfo=UTC
            )
            expires_at = min(ts + timedelta(hours=bounded_hours), end_cap)
            if expires_at <= ts:
                expires_at = ts + timedelta(hours=1)

            watch = TemporaryWatch(
                watch_id=secrets.token_hex(6),
                label=label.strip() or "Búsqueda temporal PF Cuts",
                benefit_id=benefit_id,
                start_date=start_date,
                end_date=end_date,
                weekdays=weekdays,
                time_from=time_from,
                time_to=time_to,
                before_next_booking=before_next_booking,
                expires_at=expires_at,
                created_at=ts,
                requester_id=requester_id,
                chat_id=chat_id,
            )
            self._watches[watch.watch_id] = watch
            await self._async_save()
            return watch

    async def async_cancel(self, watch_id: str) -> bool:
        async with self._lock:
            await self.async_load()
            removed = self._watches.pop(watch_id.strip(), None)
            if removed is None:
                return False
            await self._async_save()
            return True

    async def async_evaluate(
        self,
        avail_by_benefit: dict[int, BenefitAvailability],
        *,
        now_local: datetime,
        now_utc: datetime,
        club_name: str,
        entry_id: str | None,
        next_booking_start: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate all active watches against latest raw availability."""
        async with self._lock:
            await self.async_load()
            changed = self._prune_expired(now_utc)
            events: list[dict[str, Any]] = []

            for watch in list(self._watches.values()):
                matched_slots: list[tuple[BenefitAvailability, AppointmentSlot]] = []
                active_keys: set[str] = set()
                for avail in avail_by_benefit.values():
                    for slot in avail.slots:
                        if slot.start <= now_local or slot.already_booked:
                            continue
                        if watch.matches_slot(
                            slot, next_booking_start=next_booking_start
                        ):
                            active_keys.add(slot.stable_key)
                            if slot.stable_key not in watch.notified_keys:
                                matched_slots.append((avail, slot))

                pruned_notified = watch.notified_keys & active_keys
                if pruned_notified != watch.notified_keys:
                    watch.notified_keys = pruned_notified
                    changed = True

                if matched_slots:
                    matched_slots.sort(
                        key=lambda pair: (pair[1].start, pair[1].stable_key)
                    )
                    first_avail, first_slot = matched_slots[0]
                    for _, s in matched_slots:
                        watch.notified_keys.add(s.stable_key)
                    changed = True
                    events.append(
                        {
                            "watch_id": watch.watch_id,
                            "label": watch.label,
                            "entry_id": entry_id,
                            "club_name": club_name,
                            "benefit_id": first_avail.benefit_id,
                            "service_name": first_avail.benefit_name,
                            "slot_key": first_slot.stable_key,
                            "start": first_slot.start.isoformat(),
                            "end": first_slot.end.isoformat(),
                            "booking_url": first_avail.booking_url,
                            "slots_count": len(matched_slots),
                            "requester_id": watch.requester_id,
                            "chat_id": watch.chat_id,
                            "slots": [
                                {
                                    "benefit_id": a.benefit_id,
                                    "service_name": a.benefit_name,
                                    "start": s.start.isoformat(),
                                    "end": s.end.isoformat(),
                                    "slot_key": s.stable_key,
                                }
                                for a, s in matched_slots[:10]
                            ],
                        }
                    )

            if changed:
                await self._async_save()
            return events
