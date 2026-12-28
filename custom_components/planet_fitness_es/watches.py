"""Autonomous persistent watch engine, pre-authorizations, and selection contexts.

Runs 100% locally inside Home Assistant OS (zero LLM/AI polling):
- Supports NOTIFY_ONLY, NOTIFY_AND_SELECT, AUTO_BOOK, and BETTER_SLOT modes.
- Persists watches, pre-authorizations, frozen numbered selection contexts,
  in-progress booking recovery state, processed inbound message IDs, and a
  bounded recent activity log via Home Assistant's Store.
- Computes watch expiry strictly in the club's local IANA timezone.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.storage import Store

from .const import (
    ADAPTIVE_POLL_FAR_MINUTES,
    ADAPTIVE_POLL_IDLE_MINUTES,
    ADAPTIVE_POLL_MID_MINUTES,
    ADAPTIVE_POLL_NEAR_MINUTES,
    ALL_WEEKDAYS,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DEFAULT_SELECTION_TTL_MINUTES,
    DEFAULT_TIMEZONE,
    DOMAIN,
    EVENT_WATCH_ACTION_REQUIRED,
    EVENT_WATCH_BOOKED,
    EVENT_WATCH_BOOKING_FAILED,
    EVENT_WATCH_EXPIRED,
    EVENT_WATCH_MATCHED,
    EVENT_WATCH_UNKNOWN_RESULT,
    MAX_ACTIVE_WATCHES,
    MAX_HORIZON_DAYS,
    MAX_PERSISTED_NOTIFICATIONS,
    MAX_PERSISTED_SLOT_KEYS,
    MAX_PROCESSED_MESSAGE_IDS,
    MAX_WATCH_ACTIVITY_ENTRIES,
    MAX_WATCH_HORIZON_DAYS,
)
from .models import (
    SLOT_MATCH_MODE_FULL,
    SLOT_MATCH_MODES,
    AppointmentSlot,
    BenefitAvailability,
    BookingOutcome,
    BookingsFetchResult,
    CostClassification,
    NotificationStatus,
    PricingInfo,
    SelectionPreference,
    SlotFilter,
    WatchMode,
    WatchStatus,
    format_decimal_amount,
    parse_currency,
    parse_decimal_amount,
    parse_hhmm_minutes,
    parse_magicline_datetime,
    parse_zone,
)
from .reconciliation import reconcile_pending

_WATCH_STORE_VERSION = 3


class _WatchStore(Store[dict[str, Any]]):
    """Store subclass supporting seamless migration from v1 (0.4.0) and v2 (0.5.x) to v3 (0.6.0)."""

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: dict[str, Any],
    ) -> dict[str, Any]:
        if not isinstance(old_data, dict):
            return {
                "watches": [],
                "activity": [],
                "processed_message_ids": [],
                "notifications": [],
                "offer_seq": 0,
            }
        raw_watches = list(old_data.get("watches") or [])
        migrated_watches: list[dict[str, Any]] = []
        now_iso = datetime.now(UTC).isoformat()
        for item in raw_watches:
            if not isinstance(item, dict):
                continue
            w = dict(item)
            # Safety on migration: legacy AUTO_BOOK without account_hash or valid pre_auth
            # must NEVER auto-book silently; downgrade to NOTIFY_AND_SELECT and revoke pre_auth.
            if w.get("mode") == WatchMode.AUTO_BOOK.value:
                pa = w.get("pre_authorization")
                pa_expired = False
                if isinstance(pa, dict) and isinstance(pa.get("expires_at"), str):
                    try:
                        pa_expired = datetime.fromisoformat(pa["expires_at"]) <= datetime.now(UTC)
                    except ValueError:
                        pa_expired = True
                if (
                    not w.get("account_hash")
                    or not isinstance(pa, dict)
                    or not pa.get("account_hash")
                    or pa_expired
                ):
                    w["mode"] = WatchMode.NOTIFY_AND_SELECT.value
                    if isinstance(pa, dict) and not pa.get("revoked_at"):
                        pa = dict(pa)
                        pa["revoked_at"] = now_iso
                        w["pre_authorization"] = pa
            migrated_watches.append(w)

        return {
            "watches": migrated_watches,
            "activity": list(old_data.get("activity") or []),
            "processed_message_ids": list(old_data.get("processed_message_ids") or []),
            "notifications": list(old_data.get("notifications") or []),
            "offer_seq": int(old_data.get("offer_seq") or 0),
        }

_TERMINAL_STATUSES: frozenset[WatchStatus] = frozenset(
    {
        WatchStatus.BOOKED,
        WatchStatus.EXPIRED,
        WatchStatus.CANCELED,
        WatchStatus.FAILED,
    }
)
_DIGIT_EMOJIS = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟")


class SlotUnavailableBeforeBookingError(Exception):
    """Raised ONLY when a slot disappeared BEFORE any provider write was sent."""


class PreWriteValidationError(Exception):
    """Raised ONLY when validation failed BEFORE any provider write was sent."""


AutoBookCallback = Callable[
    ["AutonomousWatch", BenefitAvailability, AppointmentSlot],
    Awaitable[dict[str, Any]],
]
ReconcileBookingsCallback = Callable[[], Awaitable[BookingsFetchResult]]


def compute_watch_expiry(
    *,
    end_date: date,
    time_to: str,
    zone_id: str,
    time_from: str = DEFAULT_CUTS_TIME_FROM,
    match_mode: str = SLOT_MATCH_MODE_FULL,
    service_duration_minutes: int | None = None,
    min_lead_minutes: int = 0,
    ttl_hours: int | None = None,
    now_utc: datetime | None = None,
) -> datetime:
    """Compute exact watch expiration in UTC based on the club's real local timezone.

    Avoids UTC midnight drift (e.g. Dec 30 expiring at Dec 31 01:00 CET), supports
    overnight windows (time_to < time_from), and respects multi-day dated watches.
    """
    ts = now_utc or datetime.now(UTC)
    tz = parse_zone(zone_id)

    from_min = parse_hhmm_minutes(time_from)
    to_min = parse_hhmm_minutes(time_to)
    effective_end_date = end_date
    if (
        from_min is not None
        and to_min is not None
        and to_min < from_min
        and time_to.strip() != DEFAULT_CUTS_TIME_TO
    ):
        effective_end_date = end_date + timedelta(days=1)

    if to_min is None or to_min >= 24 * 60 or time_to.strip() == DEFAULT_CUTS_TIME_TO:
        window_end_local = datetime.combine(
            effective_end_date, time(23, 59, 59), tzinfo=tz
        )
    else:
        window_end_local = datetime.combine(
            effective_end_date, time(to_min // 60, to_min % 60), tzinfo=tz
        )

    deduct_min = max(0, int(min_lead_minutes))
    if (
        match_mode == SLOT_MATCH_MODE_FULL
        and service_duration_minutes is not None
        and service_duration_minutes > 0
        and time_to.strip() != DEFAULT_CUTS_TIME_TO
    ):
        deduct_min += int(service_duration_minutes)

    if deduct_min > 0:
        candidate_local = window_end_local - timedelta(minutes=deduct_min)
        day_start_local = datetime.combine(end_date, time(0, 0), tzinfo=tz)
        window_end_local = max(day_start_local, candidate_local)

    natural_expiry_utc = window_end_local.astimezone(UTC)
    max_cap_utc = ts + timedelta(days=MAX_WATCH_HORIZON_DAYS)
    expires_utc = min(natural_expiry_utc, max_cap_utc)

    if ttl_hours is not None:
        bounded_hours = max(1, min(int(ttl_hours), 24 * MAX_WATCH_HORIZON_DAYS))
        expires_utc = min(expires_utc, ts + timedelta(hours=bounded_hours))

    return expires_utc


def _format_price_spanish(pricing: PricingInfo) -> str:
    if pricing.classification == CostClassification.INCLUDED_IN_MEMBERSHIP:
        base = "incluida en tu membresía y sin coste adicional (0,00 €)"
    elif pricing.classification == CostClassification.FREE:
        cur = pricing.currency or "EUR"
        base = f"gratuita (0,00 {cur})"
    elif pricing.classification == CostClassification.PAID and pricing.amount is not None:
        base = f"{format_decimal_amount(pricing.amount)} {pricing.currency or ''}".strip()
    elif pricing.classification == CostClassification.CONTINGENT_REQUIRED:
        base = "requiere consumo de bono/prestación limitada"
    elif pricing.member_only_unpriced:
        base = "elegible para socio (sin importe indicado en el portal; no especifica si consume cupo)"
    else:
        base = "coste no determinado (requiere comprobación manual)"
    if pricing.consumes_contingent and pricing.classification != CostClassification.CONTINGENT_REQUIRED:
        base += " [consume bono/prestación limitada]"
    return base


def _format_date_es(d: date) -> str:
    months = (
        "",
        "enero",
        "febrero",
        "marzo",
        "abril",
        "mayo",
        "junio",
        "julio",
        "agosto",
        "septiembre",
        "octubre",
        "noviembre",
        "diciembre",
    )
    return f"{d.day} de {months[d.month]}"


@dataclass
class PreAuthorization:
    """Persistent, revocable, single-purpose logical pre-authorization for AUTO_BOOK watches."""

    auth_id: str
    watch_id: str
    entry_id: str
    account_hash: str | None
    studio_id: int
    benefit_id: int | None
    requester_id: str
    chat_id: str
    start_date: date
    end_date: date
    time_from: str
    time_to: str
    weekdays: tuple[str, ...] = ALL_WEEKDAYS
    match_mode: str = SLOT_MATCH_MODE_FULL
    zone_id: str = DEFAULT_TIMEZONE
    max_cost_amount: Decimal = Decimal("0.00")
    authorized_currency: str = "EUR"
    allow_contingent: bool = False
    allow_waiting_list: bool = False
    allow_cancel_existing: bool = False
    max_bookings: int = 1
    bookings_made: int = 0
    granted_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    revoked_at: datetime | None = None
    consumed_at: datetime | None = None

    @property
    def is_active(self) -> bool:
        return (
            self.revoked_at is None
            and self.consumed_at is None
            and self.bookings_made < self.max_bookings
        )

    def check_valid(
        self,
        *,
        now_utc: datetime,
        entry_id: str,
        account_hash: str | None,
        studio_id: int,
        benefit_id: int,
        pricing: PricingInfo,
        allow_entry_auto_booking: bool,
        allow_entry_contingent: bool,
        allow_entry_booking_writes: bool = True,
        requester_id: str | None = None,
        chat_id: str | None = None,
        slot: AppointmentSlot | None = None,
    ) -> tuple[bool, str | None]:
        """Validate every stored scope, identity, window, economic, contingent, and lifecycle invariant."""
        if not allow_entry_booking_writes:
            return False, "booking_writes_disabled_in_options"
        if not allow_entry_auto_booking:
            return False, "auto_booking_disabled_in_options"
        if self.revoked_at is not None:
            return False, "authorization_revoked"
        if self.consumed_at is not None or self.bookings_made >= self.max_bookings:
            return False, "authorization_consumed"
        if now_utc >= self.expires_at:
            return False, "authorization_expired"
        if self.entry_id != entry_id:
            return False, "entry_mismatch"
        if (self.account_hash or account_hash) and self.account_hash != account_hash:
            return False, "account_mismatch"
        if self.studio_id != studio_id:
            return False, "studio_mismatch"
        if self.benefit_id is not None and self.benefit_id != benefit_id:
            return False, "service_mismatch"
        if not self.requester_id or not self.chat_id:
            return False, "missing_requester_or_chat"
        if requester_id is not None and requester_id.strip() != self.requester_id.strip():
            return False, "requester_mismatch"
        if chat_id is not None and chat_id.strip() != self.chat_id.strip():
            return False, "chat_mismatch"

        if slot is not None:
            if slot.studio_id != self.studio_id:
                return False, "studio_mismatch"
            if self.benefit_id is not None and slot.benefit_id != self.benefit_id:
                return False, "service_mismatch"
            tz = parse_zone(self.zone_id)
            slot_day = slot.start.astimezone(tz).date()
            if slot_day < self.start_date or slot_day > self.end_date:
                return False, "date_outside_authorized_scope"
            auth_filter = SlotFilter(
                weekdays=self.weekdays,
                time_from=self.time_from,
                time_to=self.time_to,
                match_mode=self.match_mode,
            )
            if not auth_filter.matches(slot, zone_id=self.zone_id):
                return False, "time_outside_authorized_scope"

        # Strict contingent check independent of monetary amount
        if pricing.consumes_contingent:
            if not self.allow_contingent:
                return False, "contingent_not_authorized"
            if not allow_entry_contingent:
                return False, "contingent_disabled_in_options"

        if pricing.classification == CostClassification.NOT_AVAILABLE:
            return False, "service_not_available"
        if pricing.classification == CostClassification.CONTINGENT_REQUIRED:
            if pricing.amount is None or pricing.currency is None:
                return False, "unknown_cost"
            if pricing.amount > self.max_cost_amount:
                return False, "cost_exceeds_authorized_max"
            if pricing.currency != self.authorized_currency:
                return False, "currency_mismatch"
            return True, None
        if not pricing.is_bookable_cost_known or pricing.amount is None:
            return False, "unknown_cost"
        if pricing.amount > self.max_cost_amount:
            return False, "cost_exceeds_authorized_max"
        if (
            pricing.amount > Decimal(0)
            and pricing.currency != self.authorized_currency
        ):
            return False, "currency_mismatch"
        if (
            pricing.currency is not None
            and pricing.currency != self.authorized_currency
        ):
            return False, "currency_mismatch"
        return True, None

    def as_dict(self) -> dict[str, Any]:
        return {
            "auth_id": self.auth_id,
            "watch_id": self.watch_id,
            "entry_id": self.entry_id,
            "account_hash": self.account_hash,
            "studio_id": self.studio_id,
            "benefit_id": self.benefit_id,
            "requester_id": self.requester_id,
            "chat_id": self.chat_id,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "weekdays": list(self.weekdays),
            "time_from": self.time_from,
            "time_to": self.time_to,
            "match_mode": self.match_mode,
            "zone_id": self.zone_id,
            "max_cost_amount": format_decimal_amount(self.max_cost_amount) or "0.00",
            "authorized_currency": self.authorized_currency,
            "allow_contingent": self.allow_contingent,
            "allow_waiting_list": self.allow_waiting_list,
            "allow_cancel_existing": self.allow_cancel_existing,
            "max_bookings": self.max_bookings,
            "bookings_made": self.bookings_made,
            "active": self.is_active,
            "granted_at": self.granted_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "revoked_at": self.revoked_at.isoformat() if self.revoked_at else None,
            "consumed_at": self.consumed_at.isoformat() if self.consumed_at else None,
        }

    @classmethod
    def from_storage(cls, raw: dict[str, Any]) -> PreAuthorization | None:
        try:
            max_cost = parse_decimal_amount(raw.get("max_cost_amount", "0.00"))
            cur = parse_currency(raw.get("authorized_currency", "EUR"))
            if max_cost is None or cur is None:
                return None
            raw_days = raw.get("weekdays")
            if raw_days is None:
                weekdays = ALL_WEEKDAYS
            elif isinstance(raw_days, list):
                weekdays = tuple(d for d in raw_days if d in ALL_WEEKDAYS)
                if not weekdays or len(weekdays) != len(raw_days):
                    return None
            else:
                return None
            mm = str(raw.get("match_mode") or SLOT_MATCH_MODE_FULL)
            if mm not in SLOT_MATCH_MODES:
                mm = SLOT_MATCH_MODE_FULL
            return cls(
                auth_id=str(raw["auth_id"]),
                watch_id=str(raw["watch_id"]),
                entry_id=str(raw["entry_id"]),
                account_hash=raw.get("account_hash"),
                studio_id=int(raw["studio_id"]),
                benefit_id=(
                    int(raw["benefit_id"])
                    if raw.get("benefit_id") is not None
                    else None
                ),
                requester_id=str(raw["requester_id"]),
                chat_id=str(raw["chat_id"]),
                start_date=date.fromisoformat(str(raw["start_date"])),
                end_date=date.fromisoformat(str(raw["end_date"])),
                weekdays=weekdays,
                time_from=str(raw["time_from"]),
                time_to=str(raw["time_to"]),
                match_mode=mm,
                zone_id=str(raw.get("zone_id") or DEFAULT_TIMEZONE),
                max_cost_amount=max_cost,
                authorized_currency=cur,
                allow_contingent=bool(raw.get("allow_contingent", False)),
                allow_waiting_list=bool(raw.get("allow_waiting_list", False)),
                allow_cancel_existing=bool(raw.get("allow_cancel_existing", False)),
                max_bookings=max(1, int(raw.get("max_bookings", 1))),
                bookings_made=max(0, int(raw.get("bookings_made", 0))),
                granted_at=datetime.fromisoformat(str(raw["granted_at"])),
                expires_at=datetime.fromisoformat(str(raw["expires_at"])),
                revoked_at=(
                    datetime.fromisoformat(str(raw["revoked_at"]))
                    if raw.get("revoked_at")
                    else None
                ),
                consumed_at=(
                    datetime.fromisoformat(str(raw["consumed_at"]))
                    if raw.get("consumed_at")
                    else None
                ),
            )
        except (KeyError, ValueError, TypeError):
            return None


@dataclass
class PresentedOption:
    """One numbered option frozen in a SelectionContext presented to the user."""

    index: int
    slot_key: str
    benefit_id: int
    service_name: str
    start: str
    end: str
    raw_start: str
    raw_end: str
    local_time_label: str
    local_date_label: str
    pricing: dict[str, Any]
    resource_ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "slot_key": self.slot_key,
            "benefit_id": self.benefit_id,
            "service_name": self.service_name,
            "start": self.start,
            "end": self.end,
            "raw_start": self.raw_start,
            "raw_end": self.raw_end,
            "local_time_label": self.local_time_label,
            "local_date_label": self.local_date_label,
            "pricing": dict(self.pricing),
            "resource_ids": list(self.resource_ids),
        }

    @classmethod
    def from_storage(cls, raw: dict[str, Any]) -> PresentedOption | None:
        try:
            return cls(
                index=int(raw["index"]),
                slot_key=str(raw["slot_key"]),
                benefit_id=int(raw["benefit_id"]),
                service_name=str(raw["service_name"]),
                start=str(raw["start"]),
                end=str(raw["end"]),
                raw_start=str(raw["raw_start"]),
                raw_end=str(raw["raw_end"]),
                local_time_label=str(raw["local_time_label"]),
                local_date_label=str(raw["local_date_label"]),
                pricing=dict(raw.get("pricing") or {}),
                resource_ids=[int(x) for x in (raw.get("resource_ids") or [])],
            )
        except (KeyError, ValueError, TypeError):
            return None


@dataclass
class SelectionContext:
    """Frozen conversational option list persisted in HAOS so '2' always matches what the user saw."""

    context_id: str
    watch_id: str
    chat_id: str
    requester_id: str
    options: list[PresentedOption]
    presented_at: datetime
    expires_at: datetime
    conditions_summary: str
    state: str = "open"  # open | selected | expired | invalidated
    message_id: str | None = None
    reference: str = ""
    account_hash: str | None = None

    def is_open(self, now_utc: datetime) -> bool:
        return (
            self.state == "open"
            and self.presented_at <= now_utc < self.expires_at
            and self.expires_at - self.presented_at <= timedelta(minutes=DEFAULT_SELECTION_TTL_MINUTES)
            and bool(self.options)
        )

    def belongs_to(self, watch: AutonomousWatch) -> bool:
        """Only complete owner-bound offers may authorize a selection."""
        return bool(
            self.context_id
            and self.reference
            and self.watch_id == watch.watch_id
            and self.account_hash and self.account_hash == watch.account_hash
            and self.requester_id.strip() and self.requester_id == watch.requester_id
            and self.chat_id.strip() and self.chat_id == watch.chat_id
            and self.expires_at <= watch.expires_at
            and self.presented_at >= watch.created_at
            and watch.mode in (WatchMode.NOTIFY_AND_SELECT, WatchMode.BETTER_SLOT)
            and self._options_match_display(watch)
        )

    def _options_match_display(self, watch: AutonomousWatch) -> bool:
        """Check the provider interval, localized display and resource key together."""
        zone = parse_zone(watch.zone_id)
        for index, option in enumerate(self.options, 1):
            start = parse_magicline_datetime(option.raw_start, watch.zone_id)
            end = parse_magicline_datetime(option.raw_end, watch.zone_id)
            if start is None or end is None or option.index != index:
                return False
            local_start = start.astimezone(zone)
            local_end = end.astimezone(zone)
            slot = AppointmentSlot(
                studio_id=watch.studio_id, benefit_id=option.benefit_id,
                start=start, end=end, raw_start=option.raw_start, raw_end=option.raw_end,
                resource_ids=tuple(option.resource_ids),
            )
            if (
                slot.stable_key != option.slot_key
                or not watch.matches_slot(slot)
                or start.astimezone(UTC) != datetime.fromisoformat(option.start)
                or end.astimezone(UTC) != datetime.fromisoformat(option.end)
                or option.local_date_label != _format_date_es(local_start.date())
                or option.local_time_label != f"{local_start:%H:%M}-{local_end:%H:%M}"
            ):
                return False
        return True

    def option_by_index(self, idx: int) -> PresentedOption | None:
        return next((o for o in self.options if o.index == idx), None)

    def options_matching_hhmm(
        self, hhmm: str, alternative_hhmm: str | None = None
    ) -> list[PresentedOption]:
        """Return every option starting at hhmm (or alternative_hhmm for spoken 12h)."""
        targets = {hhmm.strip()}
        if alternative_hhmm:
            targets.add(alternative_hhmm.strip())
        return [o for o in self.options if o.local_time_label[:5] in targets]

    def option_by_hhmm(
        self, hhmm: str, alternative_hhmm: str | None = None
    ) -> PresentedOption | None:
        """Return the matching option ONLY when unambiguous (exactly 1 match)."""
        matches = self.options_matching_hhmm(hhmm, alternative_hhmm)
        return matches[0] if len(matches) == 1 else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "context_id": self.context_id,
            "watch_id": self.watch_id,
            "chat_id": self.chat_id,
            "requester_id": self.requester_id,
            "options": [o.as_dict() for o in self.options],
            "presented_at": self.presented_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "conditions_summary": self.conditions_summary,
            "state": self.state,
            "message_id": self.message_id,
            "reference": self.reference,
            "account_hash": self.account_hash,
        }

    @classmethod
    def from_storage(cls, raw: dict[str, Any]) -> SelectionContext | None:
        try:
            # Reject the entire offer if a damaged row would renumber or reduce it.
            if not isinstance(raw["options"], list) or not 1 <= len(raw["options"]) <= 10:
                return None
            opts: list[PresentedOption] = []
            for index, item in enumerate(raw["options"], 1):
                if not isinstance(item, dict) or not isinstance(item.get("resource_ids"), list):
                    return None
                po = PresentedOption.from_storage(item)
                if po is None or po.index != index or not po.pricing:
                    return None
                start = datetime.fromisoformat(po.start)
                end = datetime.fromisoformat(po.end)
                if start.tzinfo is None or end.tzinfo is None or end <= start:
                    return None
                opts.append(po)
            presented = datetime.fromisoformat(raw["presented_at"])
            expires = datetime.fromisoformat(raw["expires_at"])
            if presented.tzinfo is None or expires.tzinfo is None or expires <= presented:
                return None
            if any(not isinstance(raw[key], str) or not raw[key].strip() for key in (
                "context_id", "watch_id", "requester_id", "chat_id", "reference", "account_hash",
            )):
                return None
            return cls(
                context_id=str(raw["context_id"]),
                watch_id=str(raw["watch_id"]),
                chat_id=str(raw["chat_id"]),
                requester_id=str(raw["requester_id"]),
                options=opts,
                presented_at=presented,
                expires_at=expires,
                conditions_summary=str(raw.get("conditions_summary") or ""),
                state=str(raw["state"]),
                message_id=raw.get("message_id"),
                reference=str(raw.get("reference") or ""),
                account_hash=raw.get("account_hash"),
            )
        except (KeyError, ValueError, TypeError):
            return None


@dataclass
class WatchNotificationRecord:
    """Bounded persistent notification delivery record for reliable WhatsApp delivery."""

    notification_id: str
    watch_id: str
    event_type: str
    chat_id: str | None
    requester_id: str | None
    message_text: str
    created_at: datetime
    expires_at: datetime | None = None
    selection_context_id: str | None = None
    reference: str | None = None
    status: NotificationStatus = NotificationStatus.PENDING
    attempts: int = 0
    last_error: str | None = None
    bridge_message_id: str | None = None
    updated_at: datetime | None = None
    slot_keys: tuple[str, ...] = ()

    def as_dict(self, *, include_private: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "notification_id": self.notification_id,
            "watch_id": self.watch_id,
            "event_type": self.event_type,
            "reference": self.reference,
            "selection_context_id": self.selection_context_id,
            "status": self.status.value,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_private:
            out["chat_id"] = self.chat_id
            out["requester_id"] = self.requester_id
            out["message_text"] = self.message_text
            out["bridge_message_id"] = self.bridge_message_id
            out["slot_keys"] = list(self.slot_keys)
        return out

    @classmethod
    def from_storage(cls, raw: dict[str, Any]) -> WatchNotificationRecord | None:
        try:
            st_raw = str(raw.get("status") or NotificationStatus.PENDING.value)
            status = (
                NotificationStatus(st_raw)
                if st_raw in {s.value for s in NotificationStatus}
                else NotificationStatus.PENDING
            )
            return cls(
                notification_id=str(raw["notification_id"]),
                watch_id=str(raw["watch_id"]),
                event_type=str(raw["event_type"]),
                chat_id=raw.get("chat_id"),
                requester_id=raw.get("requester_id"),
                message_text=str(raw.get("message_text") or ""),
                created_at=datetime.fromisoformat(str(raw["created_at"])),
                expires_at=(
                    datetime.fromisoformat(str(raw["expires_at"]))
                    if raw.get("expires_at")
                    else None
                ),
                selection_context_id=raw.get("selection_context_id"),
                reference=raw.get("reference"),
                status=status,
                attempts=max(0, int(raw.get("attempts", 0))),
                last_error=raw.get("last_error"),
                bridge_message_id=raw.get("bridge_message_id"),
                slot_keys=tuple(str(k) for k in (raw.get("slot_keys") or [])),
                updated_at=(
                    datetime.fromisoformat(str(raw["updated_at"]))
                    if raw.get("updated_at")
                    else None
                ),
            )
        except (KeyError, ValueError, TypeError):
            return None


@dataclass
class AutonomousWatch:
    """One persistent autonomous availability watch managed inside HAOS."""

    watch_id: str
    label: str
    entry_id: str
    studio_id: int
    studio_name: str
    benefit_id: int | None
    service_name: str | None
    start_date: date
    end_date: date
    weekdays: tuple[str, ...]
    time_from: str
    time_to: str
    expires_at: datetime
    created_at: datetime
    match_mode: str = SLOT_MATCH_MODE_FULL
    zone_id: str = DEFAULT_TIMEZONE
    mode: WatchMode = WatchMode.NOTIFY_ONLY
    preference: SelectionPreference = SelectionPreference.EARLIEST
    preferred_time: str | None = None
    preferred_days: tuple[str, ...] = ()
    before_next_booking: bool = False
    service_duration_minutes: int | None = None
    min_lead_minutes: int = 0
    account_hash: str | None = None
    requester_id: str | None = None
    chat_id: str | None = None
    status: WatchStatus = WatchStatus.ACTIVE
    last_checked_at: datetime | None = None
    next_check_at: datetime | None = None
    last_notified_at: datetime | None = None
    matches_count: int = 0
    finished_reason: str | None = None
    pre_authorization: PreAuthorization | None = None
    selection_context: SelectionContext | None = None
    selection_history: list[SelectionContext] = field(default_factory=list)
    pending_booking: dict[str, Any] | None = None
    booked_booking_id: str | None = None
    booked_slot: dict[str, Any] | None = None
    notified_keys: set[str] = field(default_factory=set)

    @property
    def is_running(self) -> bool:
        return self.status not in _TERMINAL_STATUSES and self.status != WatchStatus.PAUSED

    @property
    def is_terminal(self) -> bool:
        return self.status in _TERMINAL_STATUSES

    @property
    def slot_filter(self) -> SlotFilter:
        return SlotFilter(
            weekdays=self.weekdays,
            time_from=self.time_from,
            time_to=self.time_to,
            match_mode=self.match_mode,
        )

    def matches_slot(
        self,
        slot: AppointmentSlot,
        *,
        next_booking_start: datetime | None = None,
    ) -> bool:
        if self.benefit_id is not None and slot.benefit_id != self.benefit_id:
            return False
        tz = parse_zone(self.zone_id)
        slot_day = slot.start.astimezone(tz).date()
        if slot_day < self.start_date or slot_day > self.end_date:
            return False
        if not self.slot_filter.matches(slot, zone_id=self.zone_id):
            return False
        return not (
            (self.before_next_booking or self.mode == WatchMode.BETTER_SLOT)
            and next_booking_start is not None
            and slot.start >= next_booking_start
        )

    def rank_slots(
        self,
        pairs: list[tuple[BenefitAvailability, AppointmentSlot]],
    ) -> list[tuple[BenefitAvailability, AppointmentSlot]]:
        """Deterministically rank matching slots by user preferences (zero LLM)."""
        tz = parse_zone(self.zone_id)
        pref_day_rank = {d: i for i, d in enumerate(self.preferred_days)}
        target_min = (
            parse_hhmm_minutes(self.preferred_time)
            if self.preferred_time
            else None
        )

        def _key(pair: tuple[BenefitAvailability, AppointmentSlot]) -> tuple[Any, ...]:
            slot = pair[1]
            local_start = slot.start.astimezone(tz)
            day_code = ALL_WEEKDAYS[local_start.weekday()]
            day_prio = pref_day_rank.get(day_code, len(pref_day_rank))
            start_ts = slot.start.timestamp()
            if self.preference == SelectionPreference.LATEST:
                return (day_prio, -start_ts, slot.stable_key)
            if (
                self.preference == SelectionPreference.NEAREST_TIME
                and target_min is not None
            ):
                slot_min = local_start.hour * 60 + local_start.minute
                return (day_prio, abs(slot_min - target_min), start_ts, slot.stable_key)
            # EARLIEST, BEFORE_NEXT_BOOKING, ANY -> deterministic chronological order
            return (day_prio, start_ts, slot.stable_key)

        return sorted(pairs, key=_key)

    def invalidate_selection(self, reason: str = "invalidated") -> None:
        if self.selection_context is not None and self.selection_context.state == "open":
            self.selection_context.state = reason
        for ctx in self.selection_history:
            if ctx.state == "open":
                ctx.state = reason

    def as_dict(self, *, include_private: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "watch_id": self.watch_id,
            "label": self.label,
            "entry_id": self.entry_id,
            "studio_id": self.studio_id,
            "club_name": self.studio_name,
            "benefit_id": self.benefit_id,
            "service_name": self.service_name,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "weekdays": list(self.weekdays),
            "time_from": self.time_from,
            "time_to": self.time_to,
            "match_mode": self.match_mode,
            "timezone": self.zone_id,
            "mode": self.mode.value,
            "preference": self.preference.value,
            "preferred_time": self.preferred_time,
            "preferred_days": list(self.preferred_days),
            "before_next_booking": self.before_next_booking,
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "last_checked_at": (
                self.last_checked_at.isoformat() if self.last_checked_at else None
            ),
            "next_check_at": (
                self.next_check_at.isoformat() if self.next_check_at else None
            ),
            "last_notified_at": (
                self.last_notified_at.isoformat() if self.last_notified_at else None
            ),
            "matches_count": self.matches_count,
            "notified_count": len(self.notified_keys),
            "finished_reason": self.finished_reason,
            "auto_book_authorized": bool(
                self.pre_authorization and self.pre_authorization.is_active
            ),
            "max_cost_amount": (
                format_decimal_amount(self.pre_authorization.max_cost_amount)
                if self.pre_authorization
                else "0.00"
            ),
            "authorized_currency": (
                self.pre_authorization.authorized_currency
                if self.pre_authorization
                else "EUR"
            ),
            "allow_contingent": (
                self.pre_authorization.allow_contingent
                if self.pre_authorization
                else False
            ),
            "booked_slot": self.booked_slot,
            "has_pending_selection": bool(
                self.selection_context
                and self.selection_context.state == "open"
                and self.selection_context.options
            ),
        }
        if include_private:
            out["booked_booking_id"] = self.booked_booking_id
            out["requester_id"] = self.requester_id
            out["chat_id"] = self.chat_id
            out["pre_authorization"] = (
                self.pre_authorization.as_dict() if self.pre_authorization else None
            )
            out["selection_context"] = (
                self.selection_context.as_dict() if self.selection_context else None
            )
        return out

    def to_storage(self) -> dict[str, Any]:
        return {
            "watch_id": self.watch_id,
            "label": self.label,
            "entry_id": self.entry_id,
            "account_hash": self.account_hash,
            "studio_id": self.studio_id,
            "studio_name": self.studio_name,
            "benefit_id": self.benefit_id,
            "service_name": self.service_name,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "weekdays": list(self.weekdays),
            "time_from": self.time_from,
            "time_to": self.time_to,
            "match_mode": self.match_mode,
            "zone_id": self.zone_id,
            "mode": self.mode.value,
            "preference": self.preference.value,
            "preferred_time": self.preferred_time,
            "preferred_days": list(self.preferred_days),
            "before_next_booking": self.before_next_booking,
            "service_duration_minutes": self.service_duration_minutes,
            "min_lead_minutes": self.min_lead_minutes,
            "requester_id": self.requester_id,
            "chat_id": self.chat_id,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "last_checked_at": (
                self.last_checked_at.isoformat() if self.last_checked_at else None
            ),
            "next_check_at": (
                self.next_check_at.isoformat() if self.next_check_at else None
            ),
            "last_notified_at": (
                self.last_notified_at.isoformat() if self.last_notified_at else None
            ),
            "status": self.status.value,
            "matches_count": self.matches_count,
            "finished_reason": self.finished_reason,
            "pre_authorization": (
                self.pre_authorization.as_dict() if self.pre_authorization else None
            ),
            "selection_context": (
                self.selection_context.as_dict() if self.selection_context else None
            ),
            "selection_history": [
                ctx.as_dict() for ctx in self.selection_history[-5:]
            ],
            "pending_booking": self.pending_booking,
            "booked_booking_id": self.booked_booking_id,
            "booked_slot": self.booked_slot,
            "notified_keys": sorted(self.notified_keys)[-MAX_PERSISTED_SLOT_KEYS:],
        }

    @classmethod
    def from_storage(
        cls,
        raw: dict[str, Any],
        *,
        default_entry_id: str = "",
        default_studio_id: int = 0,
        default_studio_name: str = "",
        default_zone_id: str = DEFAULT_TIMEZONE,
    ) -> AutonomousWatch | None:
        try:
            mode_raw = str(raw.get("mode") or WatchMode.NOTIFY_ONLY.value)
            mode = (
                WatchMode(mode_raw)
                if mode_raw in {m.value for m in WatchMode}
                else WatchMode.NOTIFY_ONLY
            )
            status_raw = str(raw.get("status") or WatchStatus.ACTIVE.value)
            status = (
                WatchStatus(status_raw)
                if status_raw in {s.value for s in WatchStatus}
                else WatchStatus.ACTIVE
            )
            pref_raw = str(raw.get("preference") or SelectionPreference.EARLIEST.value)
            pref = (
                SelectionPreference(pref_raw)
                if pref_raw in {p.value for p in SelectionPreference}
                else SelectionPreference.EARLIEST
            )
            match_mode = str(raw.get("match_mode") or SLOT_MATCH_MODE_FULL)
            if match_mode not in SLOT_MATCH_MODES:
                match_mode = SLOT_MATCH_MODE_FULL

            pre_auth = (
                PreAuthorization.from_storage(raw["pre_authorization"])
                if isinstance(raw.get("pre_authorization"), dict)
                else None
            )
            sel_ctx = (
                SelectionContext.from_storage(raw["selection_context"])
                if isinstance(raw.get("selection_context"), dict)
                else None
            )
            sel_hist = [
                ctx
                for item in (raw.get("selection_history") or [])
                if isinstance(item, dict)
                and (ctx := SelectionContext.from_storage(item)) is not None
            ]

            def _opt_dt(key: str) -> datetime | None:
                val = raw.get(key)
                return datetime.fromisoformat(str(val)) if isinstance(val, str) else None

            return cls(
                watch_id=str(raw["watch_id"]),
                label=str(raw.get("label") or "Búsqueda temporal PF Cuts"),
                entry_id=str(raw.get("entry_id") or default_entry_id),
                account_hash=raw.get("account_hash"),
                studio_id=int(raw.get("studio_id", default_studio_id)),
                studio_name=str(raw.get("studio_name") or default_studio_name),
                benefit_id=(
                    int(raw["benefit_id"])
                    if raw.get("benefit_id") is not None
                    else None
                ),
                service_name=raw.get("service_name"),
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
                match_mode=match_mode,
                zone_id=str(raw.get("zone_id") or default_zone_id),
                mode=mode,
                preference=pref,
                preferred_time=raw.get("preferred_time"),
                preferred_days=tuple(
                    d
                    for d in (raw.get("preferred_days") or ())
                    if d in ALL_WEEKDAYS
                ),
                before_next_booking=bool(raw.get("before_next_booking", False)),
                service_duration_minutes=(
                    int(raw["service_duration_minutes"])
                    if raw.get("service_duration_minutes") is not None
                    else None
                ),
                min_lead_minutes=max(0, int(raw.get("min_lead_minutes", 0))),
                expires_at=datetime.fromisoformat(str(raw["expires_at"])),
                created_at=datetime.fromisoformat(str(raw["created_at"])),
                last_checked_at=_opt_dt("last_checked_at"),
                next_check_at=_opt_dt("next_check_at"),
                last_notified_at=_opt_dt("last_notified_at"),
                requester_id=raw.get("requester_id"),
                chat_id=raw.get("chat_id"),
                status=status,
                matches_count=max(0, int(raw.get("matches_count", 0))),
                finished_reason=raw.get("finished_reason"),
                pre_authorization=pre_auth,
                selection_context=sel_ctx,
                selection_history=sel_hist[-5:],
                pending_booking=(
                    dict(raw["pending_booking"])
                    if isinstance(raw.get("pending_booking"), dict)
                    else None
                ),
                booked_booking_id=raw.get("booked_booking_id"),
                booked_slot=(
                    dict(raw["booked_slot"])
                    if isinstance(raw.get("booked_slot"), dict)
                    else None
                ),
                notified_keys={str(k) for k in raw.get("notified_keys") or []},
            )
        except (KeyError, ValueError, TypeError):
            return None


# Backwards-compatible alias for 0.4.0 callers/tests
TemporaryWatch = AutonomousWatch


def _build_selection_message(
    watch: AutonomousWatch,
    options: list[PresentedOption],
    conditions: list[str],
    *,
    reference: str | None = None,
) -> str:
    """Format a clear Spanish WhatsApp/notification message locally (zero LLM)."""
    svc = options[0].service_name if options else (watch.service_name or "PF Cuts")
    count = len(options)
    if count == 1:
        header = "✂️ He encontrado una cita disponible"
    else:
        header = f"✂️ He encontrado {count} citas disponibles"
    lines = [header, "", f"📍 {watch.studio_name}"]
    one_day = len({o.local_date_label for o in options}) == 1
    common_terms = len({o.benefit_id for o in options}) == 1 and len(set(conditions)) == 1
    if one_day:
        lines.append(f"📅 {options[0].local_date_label}")
    lines.append("")
    for opt, terms in zip(options, conditions, strict=True):
        badge = _DIGIT_EMOJIS[opt.index - 1] if opt.index <= len(_DIGIT_EMOJIS) else f"{opt.index}."
        day = "" if one_day else f"{opt.local_date_label} · "
        detail = "" if common_terms else f" · {opt.service_name} — {terms}"
        lines.append(f"{badge} {day}{opt.local_time_label}{detail}")
    if common_terms:
        lines.extend(("", f"✂️ {svc} — {conditions[0]}."))
    if watch.mode in (WatchMode.NOTIFY_AND_SELECT, WatchMode.BETTER_SLOT):
        lines.append("")
        if count == 1:
            lines.append("¿Quieres que la reserve? Responde «cógela» o «sigue buscando».")
        else:
            lines.append(
                "¿Quieres que reserve alguna? Puedes responder con el número o la hora."
            )
        if reference:
            lines.append(f"Referencia: {reference} (p. ej. «{reference} 1» si hay varias listas).")
    return "\n".join(lines)


def _build_booked_message(
    watch: AutonomousWatch,
    avail: BenefitAvailability,
    slot: AppointmentSlot,
) -> str:
    tz = parse_zone(watch.zone_id)
    st = slot.start.astimezone(tz)
    en = slot.end.astimezone(tz)
    price_line = (
        f"{format_decimal_amount(avail.pricing.amount) or '0.00'} "
        f"{avail.pricing.currency or 'EUR'}"
    )
    return "\n".join(
        [
            "✅ ¡Cita reservada!",
            "",
            f"✂️ {avail.benefit_name}",
            f"📍 {watch.studio_name}",
            f"📅 {_format_date_es(st.date())}",
            f"🕓 {st.strftime('%H:%M')}-{en.strftime('%H:%M')}",
            f"💶 {price_line}",
            "",
            "La reserva aparece confirmada en Planet Fitness.",
            "He finalizado la búsqueda.",
        ]
    )


class WatchManager:
    """Concurrency-safe persistent manager for autonomous availability watches."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        *,
        studio_id: int = 0,
        studio_name: str = "",
        zone_id: str = DEFAULT_TIMEZONE,
        account_hash: str | None = None,
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._studio_id = studio_id
        self._studio_name = studio_name
        self._zone_id = zone_id
        self._account_hash = account_hash
        self._store: Store[dict[str, Any]] = _WatchStore(
            hass, _WATCH_STORE_VERSION, f"{DOMAIN}.{entry_id}.watches"
        )
        self._lock = asyncio.Lock()
        self._loaded = False
        self._watches: dict[str, AutonomousWatch] = {}
        self._activity: list[dict[str, Any]] = []
        self._processed_message_ids: list[str] = []
        self._inflight_message_ids: set[str] = set()
        self._notifications: list[WatchNotificationRecord] = []
        self._offer_seq: int = 0
        self.direct_pending: dict[str, Any] | None = None
        self.dispatching = False
        self.closing = False
        self._recent_writes: list[dict[str, Any]] = []

    def _allocate_offer_reference(self) -> str:
        self._offer_seq += 1
        return f"P{self._offer_seq}"

    def _enqueue_notification(
        self,
        *,
        watch: AutonomousWatch,
        event_type: str,
        message_text: str,
        now_utc: datetime,
        expires_at: datetime | None = None,
        selection_context_id: str | None = None,
        reference: str | None = None,
        slot_keys: tuple[str, ...] = (),
    ) -> WatchNotificationRecord:
        rec = WatchNotificationRecord(
            notification_id=secrets.token_hex(6),
            watch_id=watch.watch_id,
            event_type=event_type,
            chat_id=watch.chat_id,
            requester_id=watch.requester_id,
            message_text=message_text,
            created_at=now_utc,
            expires_at=expires_at,
            selection_context_id=selection_context_id,
            reference=reference,
            slot_keys=slot_keys,
            status=NotificationStatus.PENDING,
            attempts=0,
            updated_at=now_utc,
        )
        self._notifications.append(rec)
        if len(self._notifications) > MAX_PERSISTED_NOTIFICATIONS:
            self._notifications = self._notifications[-MAX_PERSISTED_NOTIFICATIONS:]
        return rec

    def _offer_obsolete(self, rec: WatchNotificationRecord, now_utc: datetime) -> bool:
        """A stale list must not be sent after an outage, pause or slot change."""
        if rec.event_type != EVENT_WATCH_MATCHED:
            return False
        watch = self._watches.get(rec.watch_id)
        if (
            watch is None or not watch.is_running or watch.expires_at <= now_utc
            or watch.pending_booking is not None or not rec.expires_at
            or not rec.slot_keys or not watch.notified_keys.issuperset(rec.slot_keys)
        ):
            return True
        if not rec.selection_context_id:
            return watch.mode != WatchMode.NOTIFY_ONLY
        return not any(
            ctx and ctx.context_id == rec.selection_context_id and ctx.is_open(now_utc)
            for ctx in (watch.selection_context, *watch.selection_history)
        )

    def _expire_due_notifications(self, now_utc: datetime) -> bool:
        changed = False
        for rec in self._notifications:
            if rec.status not in (
                NotificationStatus.GENERATED, NotificationStatus.PENDING, NotificationStatus.FAILED
            ):
                continue
            if (rec.expires_at is not None and now_utc >= rec.expires_at) or self._offer_obsolete(rec, now_utc):
                rec.status = NotificationStatus.EXPIRED
                rec.updated_at = now_utc
                changed = True
        return changed

    @property
    def pending_notifications_count(self) -> int:
        return sum(
            1
            for n in self._notifications
            if n.status in (NotificationStatus.PENDING, NotificationStatus.FAILED)
        )

    @property
    def active_count(self) -> int:
        return sum(1 for w in self._watches.values() if not w.is_terminal)

    @property
    def recent_activity(self) -> list[dict[str, Any]]:
        return list(self._activity[-MAX_WATCH_ACTIVITY_ENTRIES:])

    def snapshot_public_summary(self) -> dict[str, Any]:
        """Privacy-safe summary for HA sensor attributes (no phones, tokens, or PII)."""
        active = [
            w.as_dict(include_private=False)
            for w in sorted(self._watches.values(), key=lambda x: x.created_at)
            if not w.is_terminal
        ]
        return {
            "active_watches_count": len(active),
            "pending_notifications_count": self.pending_notifications_count,
            "watches": active,
            "recent_activity": list(self._activity[-10:]),
        }

    def _record_activity(
        self,
        event_type: str,
        watch: AutonomousWatch,
        message: str,
        *,
        now_utc: datetime | None = None,
    ) -> None:
        ts = now_utc or datetime.now(UTC)
        self._activity.append(
            {
                "timestamp": ts.isoformat(),
                "event": event_type,
                "watch_id": watch.watch_id,
                "label": watch.label,
                "status": watch.status.value,
                "mode": watch.mode.value,
                "summary": message[:240],
            }
        )
        if len(self._activity) > MAX_WATCH_ACTIVITY_ENTRIES:
            self._activity = self._activity[-MAX_WATCH_ACTIVITY_ENTRIES:]

    async def async_load(self) -> None:
        if self._loaded:
            return
        raw = await self._store.async_load()
        if raw is not None and (not isinstance(raw, dict) or not isinstance(raw.get("watches"), list)):
            raise HomeAssistantError("Invalid watch store. Writes blocked")
        if isinstance(raw, dict):
            self.direct_pending = raw.get("direct_pending")
            self._recent_writes = list(raw.get("recent_writes", []))
            if self.direct_pending is not None and not isinstance(self.direct_pending, dict):
                raise HomeAssistantError("Invalid pending operation")
            if isinstance(raw.get("watches"), list):
                for item in raw["watches"]:
                    if isinstance(item, dict):
                        w = AutonomousWatch.from_storage(
                            item,
                            default_entry_id=self._entry_id,
                            default_studio_id=self._studio_id,
                            default_studio_name=self._studio_name,
                            default_zone_id=self._zone_id,
                        )
                        if w is None or w.watch_id in self._watches:
                            raise HomeAssistantError("Unreadable or duplicate watch")
                        if w.pending_booking and w.pending_booking.get("phase") == "preparing":
                            # This phase precedes the independently verified dispatch record.
                            w.status = WatchStatus.ACTION_REQUIRED
                            w.finished_reason = "interrupted_before_dispatch"
                            w.pending_booking = None
                            if w.pre_authorization:
                                w.pre_authorization.revoked_at = datetime.now(UTC)
                        self._watches[w.watch_id] = w
                    else:
                        raise HomeAssistantError("Unreadable watch state")
            if isinstance(raw.get("activity"), list):
                self._activity = [
                    a for a in raw["activity"][-MAX_WATCH_ACTIVITY_ENTRIES:]
                    if isinstance(a, dict)
                ]
            if isinstance(raw.get("processed_message_ids"), list):
                self._processed_message_ids = [
                    str(m) for m in raw["processed_message_ids"][-MAX_PROCESSED_MESSAGE_IDS:]
                ]
            if isinstance(raw.get("notifications"), list):
                self._notifications = [
                    rec
                    for item in raw["notifications"][-MAX_PERSISTED_NOTIFICATIONS:]
                    if isinstance(item, dict)
                    and (rec := WatchNotificationRecord.from_storage(item)) is not None
                ]
            if isinstance(raw.get("offer_seq"), int) and raw["offer_seq"] >= 0:
                self._offer_seq = raw["offer_seq"]
        self._loaded = True

    async def _async_save(self) -> None:
        # Keep non-terminal watches + up to 10 most recent finished watches for history
        active = [w for w in self._watches.values() if not w.is_terminal]
        finished = sorted(
            (w for w in self._watches.values() if w.is_terminal),
            key=lambda x: x.last_checked_at or x.created_at,
        )[-10:]
        self._watches = {w.watch_id: w for w in (*active, *finished)}
        await self._store.async_save(
            {
                "watches": [w.to_storage() for w in self._watches.values()],
                "activity": self._activity[-MAX_WATCH_ACTIVITY_ENTRIES:],
                "processed_message_ids": self._processed_message_ids[
                    -MAX_PROCESSED_MESSAGE_IDS:
                ],
                "notifications": [
                    n.as_dict(include_private=True)
                    for n in self._notifications[-MAX_PERSISTED_NOTIFICATIONS:]
                ],
                "offer_seq": self._offer_seq,
                "direct_pending": self.direct_pending,
                "recent_writes": self._recent_writes,
            }
        )

    def check_dispatch(self, watch_id: str | None = None) -> None:
        """All write paths for this account share one uncertainty barrier."""
        if self.closing or not self._account_hash:
            raise ServiceValidationError("Member entry is not ready")
        if self.direct_pending is not None or any(
            w.watch_id != watch_id
            and (w.pending_booking is not None or w.status in (
                WatchStatus.BOOKING_IN_PROGRESS, WatchStatus.UNKNOWN_RESULT
            ))
            for w in self._watches.values()
        ):
            raise ServiceValidationError("Comprueba Mis reservas. Hay una operación sin resolver")

    async def async_prepare_dispatch(
        self, evidence: dict[str, Any], watch: AutonomousWatch | None
    ) -> dict[str, Any]:
        """Run under the account write lock. Store can log and swallow write errors."""
        async with self._lock:
            self.check_dispatch(watch.watch_id if watch else None)
            now = datetime.now(UTC)
            self._recent_writes = [r for r in self._recent_writes if r["until"] > now.timestamp()]
            if any(r["key"] == evidence["key"] for r in self._recent_writes):
                raise ServiceValidationError("Operation already submitted")
            if watch:
                if (self._watches.get(watch.watch_id) is not watch
                        or watch.status != WatchStatus.BOOKING_IN_PROGRESS
                        or not watch.pending_booking
                        or watch.pending_booking.get("phase") != "preparing"):
                    raise ServiceValidationError("Watch changed before dispatch")
                record = watch.pending_booking
            else:
                record = {}
                self.direct_pending = record
            record.update(evidence, entry_id=self._entry_id, account_hash=self._account_hash,
                          operation_id=secrets.token_hex(16), phase="dispatch", attempts=0)
            await self._async_save()
            # A second Store has no in-memory pending write. Verify the persisted evidence.
            disk = await Store(self._hass, _WATCH_STORE_VERSION, self._store.key).async_load()
            saved = (next((w.get("pending_booking") for w in disk["watches"]
                           if w["watch_id"] == watch.watch_id), None)
                     if disk and watch else (disk or {}).get("direct_pending"))
            if saved != record:
                raise HomeAssistantError("Cannot verify durable booking evidence. Write aborted")
            return record

    async def async_note_response(self, record: dict[str, Any], booking_id: str | None,
                                  *, malformed: bool = False) -> None:
        async with self._lock:
            record.update(booking_id=booking_id, malformed=malformed)
            await self._async_save()

    async def async_finish_dispatch(self, record: dict[str, Any], result: dict[str, Any]) -> None:
        async with self._lock:
            if result.get("confirmed") is True:
                self._recent_writes.append({"key": record["key"],
                                            "until": datetime.now(UTC).timestamp() + 900})
                self._recent_writes = self._recent_writes[-64:]
                if record is self.direct_pending:
                    self.direct_pending = None
            else:
                record["phase"] = result.get("outcome") or "unknown_result"
            await self._async_save()

    async def async_remove_storage(self) -> None:
        async with self._lock:
            self._watches.clear()
            self._activity.clear()
            self._processed_message_ids.clear()
            self._notifications.clear()
            self._offer_seq = 0
            await self._store.async_remove()

    async def async_list_notifications(
        self,
        *,
        status: NotificationStatus | None = None,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            if self._expire_due_notifications(ts):
                await self._async_save()
            return [
                n.as_dict(include_private=True)
                for n in self._notifications
                if status is None or n.status == status
            ]

    async def async_acknowledge_notification(
        self,
        notification_id: str,
        *,
        status: NotificationStatus,
        bridge_message_id: str | None = None,
        error: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Update persistent delivery state and optionally bind outbound message_id."""
        nid = notification_id.strip()
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            self._expire_due_notifications(ts)
            rec = next((n for n in self._notifications if n.notification_id == nid), None)
            if rec is None:
                return None
            if rec.status == NotificationStatus.DELIVERED:
                return rec.as_dict(include_private=True)
            if rec.status == NotificationStatus.EXPIRED:
                return rec.as_dict(include_private=True)
            if rec.status == NotificationStatus.ACCEPTED_BY_BRIDGE and status != NotificationStatus.DELIVERED:
                return rec.as_dict(include_private=True)
            if bridge_message_id and rec.bridge_message_id and bridge_message_id.strip() != rec.bridge_message_id:
                return rec.as_dict(include_private=True)
            rec.attempts += 1
            rec.status = status
            rec.last_error = error
            rec.updated_at = ts
            if (
                status in (NotificationStatus.ACCEPTED_BY_BRIDGE, NotificationStatus.DELIVERED)
                and bridge_message_id and bridge_message_id.strip()
            ):
                mid = bridge_message_id.strip()
                rec.bridge_message_id = mid
                if rec.selection_context_id:
                    w = self._watches.get(rec.watch_id)
                    if w is not None:
                        all_ctxs = [
                            c
                            for c in (w.selection_context, *w.selection_history)
                            if c is not None
                        ]
                        dup = any(
                            c.message_id == mid
                            for ow in self._watches.values()
                            for c in (ow.selection_context, *ow.selection_history)
                            if c is not None
                        )
                        if not dup:
                            target_ctx = next(
                                (c for c in all_ctxs if c.context_id == rec.selection_context_id),
                                None,
                            )
                            if target_ctx is not None and target_ctx.message_id is None:
                                target_ctx.message_id = mid
            await self._async_save()
            return rec.as_dict(include_private=True)

    def _expire_due_watches(self, now_utc: datetime) -> list[dict[str, Any]]:
        expired_events: list[dict[str, Any]] = []
        self._expire_due_notifications(now_utc)
        for w in self._watches.values():
            if w.is_terminal:
                continue
            # Never expire a watch with an in-flight or uncertain booking awaiting reconciliation!
            if w.pending_booking is not None or w.status in (
                WatchStatus.BOOKING_IN_PROGRESS,
                WatchStatus.UNKNOWN_RESULT,
            ):
                continue
            for hist_ctx in w.selection_history:
                if hist_ctx.state == "open" and now_utc >= hist_ctx.expires_at:
                    hist_ctx.state = "expired"
            if (
                w.selection_context
                and w.selection_context.state == "open"
                and now_utc >= w.selection_context.expires_at
            ):
                w.selection_context.state = "expired"
                if w.status == WatchStatus.AWAITING_SELECTION:
                    w.status = WatchStatus.WAITING_FOR_AVAILABILITY
            if w.expires_at <= now_utc:
                w.status = WatchStatus.EXPIRED
                w.finished_reason = "expired"
                w.invalidate_selection("expired")
                if w.pre_authorization and w.pre_authorization.revoked_at is None:
                    w.pre_authorization.revoked_at = now_utc
                msg = (
                    f"⌛ Búsqueda finalizada sin cita: {w.label} "
                    f"({w.studio_name}, {_format_date_es(w.end_date)} {w.time_from}-{w.time_to})."
                )
                self._record_activity("expired", w, msg, now_utc=now_utc)
                nrec = self._enqueue_notification(
                    watch=w,
                    event_type=EVENT_WATCH_EXPIRED,
                    message_text=msg,
                    now_utc=now_utc,
                )
                expired_events.append(
                    {
                        "event_type": EVENT_WATCH_EXPIRED,
                        "payload": {
                            "notification_id": nrec.notification_id,
                            "watch_id": w.watch_id,
                            "label": w.label,
                            "entry_id": w.entry_id,
                            "club_name": w.studio_name,
                            "requester_id": w.requester_id,
                            "chat_id": w.chat_id,
                            "reason": "expired",
                            "message_text": msg,
                        },
                    }
                )
        return expired_events

    def recommended_poll_interval_minutes(
        self,
        now_local: datetime,
        *,
        default_interval: int,
        adaptive_enabled: bool = True,
        max_horizon_days: int = MAX_HORIZON_DAYS,
    ) -> int:
        """Compute adaptive PF Cuts polling interval using real elapsed time (DST-aware)."""
        if not adaptive_enabled:
            return default_interval
        now_utc = now_local.astimezone(UTC)
        today = now_local.date()
        max_queryable_day = today + timedelta(days=max_horizon_days - 1)
        min_interval: int | None = None
        for w in self._watches.values():
            if not w.is_running:
                continue
            if w.start_date > max_queryable_day:
                continue
            tz = parse_zone(w.zone_id)
            from_min = parse_hhmm_minutes(w.time_from)
            if from_min is None:
                from_min = 0
            to_min = parse_hhmm_minutes(w.time_to)
            if to_min is None or w.time_to.strip() == DEFAULT_CUTS_TIME_TO:
                to_min = 24 * 60
            overnight = to_min < from_min

            first_d = max(w.start_date, today)
            last_d = min(w.end_date, max_queryable_day)
            earliest_wait_sec: float | None = None
            cursor = first_d
            while cursor <= last_d:
                day_code = ALL_WEEKDAYS[cursor.weekday()]
                if day_code in w.weekdays:
                    win_start_local = datetime.combine(
                        cursor, time(from_min // 60, from_min % 60), tzinfo=tz
                    )
                    end_d = cursor + timedelta(days=1) if overnight else cursor
                    if to_min >= 24 * 60:
                        win_end_local = datetime.combine(
                            end_d, time(23, 59, 59), tzinfo=tz
                        )
                    else:
                        win_end_local = datetime.combine(
                            end_d, time(to_min // 60, to_min % 60), tzinfo=tz
                        )
                    if win_end_local.astimezone(UTC) > now_utc:
                        wait_sec = max(
                            0.0,
                            (win_start_local.astimezone(UTC) - now_utc).total_seconds(),
                        )
                        earliest_wait_sec = wait_sec
                        break
                cursor += timedelta(days=1)

            if earliest_wait_sec is None:
                continue
            if earliest_wait_sec <= 48 * 3600:
                cand = ADAPTIVE_POLL_NEAR_MINUTES
            elif earliest_wait_sec <= 7 * 24 * 3600:
                cand = ADAPTIVE_POLL_MID_MINUTES
            else:
                cand = ADAPTIVE_POLL_FAR_MINUTES
            if min_interval is None or cand < min_interval:
                min_interval = cand
        if min_interval is None:
            return max(default_interval, ADAPTIVE_POLL_IDLE_MINUTES)
        return min_interval

    def required_query_horizon(
        self,
        now_local: datetime,
        *,
        base_horizon_days: int,
        max_horizon_days: int = MAX_HORIZON_DAYS,
    ) -> int:
        """Return shared horizon covering active queryable watches in one fetch."""
        today = now_local.date()
        max_day = today + timedelta(days=max_horizon_days - 1)
        needed = base_horizon_days
        for w in self._watches.values():
            if not w.is_running:
                continue
            if w.start_date > max_day:
                continue
            capped_end = min(w.end_date, max_day)
            days_needed = (capped_end - today).days + 1
            if days_needed > needed:
                needed = days_needed
        return max(1, min(needed, max_horizon_days))

    def has_processed_message_id(self, message_id: str | None) -> bool:
        if not message_id or not message_id.strip():
            return False
        mid = message_id.strip()
        return mid in self._processed_message_ids or mid in self._inflight_message_ids

    async def async_claim_message_id(self, message_id: str | None) -> bool:
        """Atomically claim a message_id under lock; returns False if duplicate/in-flight."""
        if not message_id or not message_id.strip():
            return True
        mid = message_id.strip()
        async with self._lock:
            await self.async_load()
            if mid in self._processed_message_ids or mid in self._inflight_message_ids:
                return False
            self._inflight_message_ids.add(mid)
            return True

    async def async_release_message_id(
        self, message_id: str | None, *, persist: bool
    ) -> None:
        """Finalize or release an in-flight message_id claim."""
        if not message_id or not message_id.strip():
            return
        mid = message_id.strip()
        async with self._lock:
            await self.async_load()
            self._inflight_message_ids.discard(mid)
            if persist and mid not in self._processed_message_ids:
                self._processed_message_ids.append(mid)
                if len(self._processed_message_ids) > MAX_PROCESSED_MESSAGE_IDS:
                    self._processed_message_ids = self._processed_message_ids[
                        -MAX_PROCESSED_MESSAGE_IDS:
                    ]
                await self._async_save()

    async def async_mark_message_processed(self, message_id: str | None) -> None:
        await self.async_release_message_id(message_id, persist=True)

    async def async_list(
        self,
        *,
        include_finished: bool = False,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            if self._expire_due_watches(ts):
                await self._async_save()
            items = [
                w.as_dict()
                for w in sorted(self._watches.values(), key=lambda x: x.created_at)
                if include_finished or not w.is_terminal
            ]
            return items

    async def async_get(
        self, watch_id: str, *, now_utc: datetime | None = None
    ) -> AutonomousWatch | None:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            if self._expire_due_watches(ts):
                await self._async_save()
            return self._watches.get(watch_id.strip())

    async def async_get_history(self) -> list[dict[str, Any]]:
        async with self._lock:
            await self.async_load()
            return list(self._activity[-MAX_WATCH_ACTIVITY_ENTRIES:])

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
        match_mode: str = SLOT_MATCH_MODE_FULL,
        mode: WatchMode = WatchMode.NOTIFY_ONLY,
        preference: SelectionPreference = SelectionPreference.EARLIEST,
        preferred_time: str | None = None,
        preferred_days: tuple[str, ...] = (),
        before_next_booking: bool = False,
        service_name: str | None = None,
        service_duration_minutes: int | None = None,
        min_lead_minutes: int = 0,
        ttl_hours: int | None = None,
        requester_id: str | None = None,
        chat_id: str | None = None,
        authorize_auto_book: bool = False,
        max_cost_amount: Decimal = Decimal("0.00"),
        authorized_currency: str = "EUR",
        allow_contingent: bool = False,
        allow_waiting_list: bool = False,
        now_utc: datetime | None = None,
    ) -> AutonomousWatch:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            self._expire_due_watches(ts)
            active_now = sum(1 for w in self._watches.values() if not w.is_terminal)
            if active_now >= MAX_ACTIVE_WATCHES:
                raise ValueError(
                    f"Maximum of {MAX_ACTIVE_WATCHES} active watches reached"
                )
            if end_date < start_date:
                raise ValueError("end_date must be >= start_date")
            if match_mode not in SLOT_MATCH_MODES:
                raise ValueError(f"Unsupported match_mode: {match_mode}")

            expires_at = compute_watch_expiry(
                end_date=end_date,
                time_from=time_from,
                time_to=time_to,
                zone_id=self._zone_id,
                match_mode=match_mode,
                service_duration_minutes=service_duration_minutes,
                min_lead_minutes=min_lead_minutes,
                ttl_hours=ttl_hours,
                now_utc=ts,
            )
            if expires_at <= ts:
                raise ValueError(
                    "The requested date/time window has already passed in the club timezone"
                )

            wid = secrets.token_hex(6)
            pre_auth: PreAuthorization | None = None
            if mode == WatchMode.AUTO_BOOK:
                if not authorize_auto_book:
                    raise ValueError(
                        "AUTO_BOOK mode requires explicit pre-authorization (authorize_auto_book=true)"
                    )
                if not requester_id or not chat_id:
                    raise ValueError(
                        "AUTO_BOOK requires explicit requester_id and chat_id"
                    )
                pre_auth = PreAuthorization(
                    auth_id=secrets.token_hex(8),
                    watch_id=wid,
                    entry_id=self._entry_id,
                    account_hash=self._account_hash,
                    studio_id=self._studio_id,
                    benefit_id=benefit_id,
                    requester_id=requester_id.strip(),
                    chat_id=chat_id.strip(),
                    start_date=start_date,
                    end_date=end_date,
                    weekdays=weekdays,
                    time_from=time_from,
                    time_to=time_to,
                    match_mode=match_mode,
                    zone_id=self._zone_id,
                    max_cost_amount=max_cost_amount,
                    authorized_currency=authorized_currency,
                    allow_contingent=allow_contingent,
                    allow_waiting_list=allow_waiting_list,
                    allow_cancel_existing=False,
                    max_bookings=1,
                    bookings_made=0,
                    granted_at=ts,
                    expires_at=expires_at,
                )

            watch = AutonomousWatch(
                watch_id=wid,
                label=label.strip() or "Búsqueda temporal PF Cuts",
                entry_id=self._entry_id,
                account_hash=self._account_hash,
                studio_id=self._studio_id,
                studio_name=self._studio_name,
                benefit_id=benefit_id,
                service_name=service_name,
                start_date=start_date,
                end_date=end_date,
                weekdays=weekdays,
                time_from=time_from,
                time_to=time_to,
                match_mode=match_mode,
                zone_id=self._zone_id,
                mode=mode,
                preference=preference,
                preferred_time=preferred_time,
                preferred_days=preferred_days,
                before_next_booking=(
                    before_next_booking or mode == WatchMode.BETTER_SLOT
                ),
                service_duration_minutes=service_duration_minutes,
                min_lead_minutes=min_lead_minutes,
                expires_at=expires_at,
                created_at=ts,
                requester_id=requester_id,
                chat_id=chat_id,
                status=WatchStatus.WAITING_FOR_AVAILABILITY,
                pre_authorization=pre_auth,
            )
            self._watches[wid] = watch
            self._record_activity(
                "created",
                watch,
                f"Búsqueda creada ({mode.value}): {watch.start_date}-{watch.end_date} {time_from}-{time_to}",
                now_utc=ts,
            )
            await self._async_save()
            return watch

    async def async_update(
        self,
        watch_id: str,
        *,
        label: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        weekdays: tuple[str, ...] | None = None,
        time_from: str | None = None,
        time_to: str | None = None,
        match_mode: str | None = None,
        mode: WatchMode | None = None,
        preference: SelectionPreference | None = None,
        preferred_time: str | None = None,
        preferred_days: tuple[str, ...] | None = None,
        before_next_booking: bool | None = None,
        reauthorize_auto_book: bool = False,
        now_utc: datetime | None = None,
    ) -> AutonomousWatch:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            w = self._watches.get(watch_id.strip())
            if w is None or w.is_terminal:
                raise ValueError(f"Active watch not found: {watch_id}")
            if w.status == WatchStatus.BOOKING_IN_PROGRESS or w.pending_booking is not None:
                raise ValueError(
                    "Cannot update watch while a booking is in progress or pending reconciliation"
                )

            new_start = start_date if start_date is not None else w.start_date
            new_end = end_date if end_date is not None else w.end_date
            if new_end < new_start:
                raise ValueError("end_date must be >= start_date")
            new_from = time_from if time_from is not None else w.time_from
            new_to = time_to if time_to is not None else w.time_to
            new_match_mode = match_mode if match_mode is not None else w.match_mode
            if new_match_mode not in SLOT_MATCH_MODES:
                raise ValueError(f"Unsupported match_mode: {new_match_mode}")

            scope_changed = (
                new_start != w.start_date
                or new_end != w.end_date
                or new_from != w.time_from
                or new_to != w.time_to
                or (weekdays is not None and weekdays != w.weekdays)
                or new_match_mode != w.match_mode
                or (preferred_days is not None and preferred_days != w.preferred_days)
                or (preferred_time is not None and preferred_time != w.preferred_time)
                or (preference is not None and preference != w.preference)
                or (before_next_booking is not None and before_next_booking != w.before_next_booking)
                or (mode is not None and mode != w.mode)
            )

            # Any scope change ALWAYS revokes prior AUTO_BOOK pre-authorization;
            # caller must explicitly invoke authorize_auto_booking with requester+chat.
            if (
                scope_changed
                and w.pre_authorization is not None
                and w.pre_authorization.revoked_at is None
            ):
                w.pre_authorization.revoked_at = ts
                if w.mode == WatchMode.AUTO_BOOK and mode is None:
                    w.mode = WatchMode.NOTIFY_AND_SELECT

            if label is not None:
                w.label = label.strip() or w.label
            w.start_date = new_start
            w.end_date = new_end
            if weekdays is not None:
                w.weekdays = weekdays
            w.time_from = new_from
            w.time_to = new_to
            w.match_mode = new_match_mode
            if preference is not None:
                w.preference = preference
            if preferred_time is not None:
                w.preferred_time = preferred_time or None
            if preferred_days is not None:
                w.preferred_days = preferred_days
            if before_next_booking is not None:
                w.before_next_booking = before_next_booking
            if mode is not None:
                if mode == WatchMode.AUTO_BOOK and not (
                    w.pre_authorization and w.pre_authorization.is_active
                ):
                    raise ValueError(
                        "Switching to AUTO_BOOK requires explicit authorize_auto_booking call"
                    )
                w.mode = mode
                if mode != WatchMode.AUTO_BOOK and w.pre_authorization:
                    w.pre_authorization.revoked_at = ts

            w.expires_at = compute_watch_expiry(
                end_date=w.end_date,
                time_from=w.time_from,
                time_to=w.time_to,
                zone_id=w.zone_id,
                match_mode=w.match_mode,
                service_duration_minutes=w.service_duration_minutes,
                min_lead_minutes=w.min_lead_minutes,
                now_utc=ts,
            )

            if scope_changed:
                w.invalidate_selection("invalidated")
                w.notified_keys.clear()
                if w.status in (
                    WatchStatus.AWAITING_SELECTION,
                    WatchStatus.MATCHES_FOUND,
                    WatchStatus.ACTION_REQUIRED,
                ):
                    w.status = WatchStatus.WAITING_FOR_AVAILABILITY
            else:
                w.invalidate_selection("invalidated")

            self._record_activity(
                "updated",
                w,
                f"Búsqueda actualizada: {w.start_date}-{w.end_date} {w.time_from}-{w.time_to} ({w.mode.value})",
                now_utc=ts,
            )
            await self._async_save()
            return w

    async def async_pause(
        self, watch_id: str, *, now_utc: datetime | None = None
    ) -> AutonomousWatch:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            w = self._watches.get(watch_id.strip())
            if w is None or w.is_terminal:
                raise ValueError(f"Active watch not found: {watch_id}")
            if w.pending_booking is not None or w.status in (
                WatchStatus.BOOKING_IN_PROGRESS,
                WatchStatus.UNKNOWN_RESULT,
            ):
                raise ValueError(
                    "Cannot pause watch while a booking is in progress or awaiting reconciliation"
                )
            w.status = WatchStatus.PAUSED
            w.invalidate_selection("invalidated")
            self._record_activity("paused", w, "Búsqueda pausada", now_utc=ts)
            await self._async_save()
            return w

    async def async_resume(
        self, watch_id: str, *, now_utc: datetime | None = None
    ) -> AutonomousWatch:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            w = self._watches.get(watch_id.strip())
            if w is None or w.is_terminal:
                raise ValueError(f"Active watch not found: {watch_id}")
            if w.pending_booking is not None or w.status in (
                WatchStatus.BOOKING_IN_PROGRESS,
                WatchStatus.UNKNOWN_RESULT,
            ):
                raise ValueError(
                    "Watch has an unconfirmed booking operation; check Mis reservas before resuming"
                )
            if w.expires_at <= ts:
                w.status = WatchStatus.EXPIRED
                w.finished_reason = "expired"
                await self._async_save()
                raise ValueError("Watch has already expired and cannot be resumed")
            w.status = WatchStatus.WAITING_FOR_AVAILABILITY
            self._record_activity("resumed", w, "Búsqueda reanudada", now_utc=ts)
            await self._async_save()
            return w

    async def async_authorize_auto_booking(
        self,
        watch_id: str,
        *,
        requester_id: str,
        chat_id: str,
        max_cost_amount: Decimal = Decimal("0.00"),
        authorized_currency: str = "EUR",
        allow_contingent: bool = False,
        allow_waiting_list: bool = False,
        now_utc: datetime | None = None,
    ) -> AutonomousWatch:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            w = self._watches.get(watch_id.strip())
            if w is None or w.is_terminal:
                raise ValueError(f"Active watch not found: {watch_id}")
            if w.pending_booking is not None or w.status in (
                WatchStatus.BOOKING_IN_PROGRESS,
                WatchStatus.UNKNOWN_RESULT,
            ):
                raise ValueError(
                    "Cannot authorize auto-booking while an uncertain booking operation is pending"
                )
            if w.requester_id and requester_id.strip() != w.requester_id.strip():
                raise ValueError("Only the watch requester can authorize auto-booking")
            if w.chat_id and chat_id.strip() != w.chat_id.strip():
                raise ValueError("Only the original chat may authorize booking")
            w.invalidate_selection("invalidated")
            w.requester_id = requester_id.strip()
            w.chat_id = chat_id.strip()
            w.mode = WatchMode.AUTO_BOOK
            w.pre_authorization = PreAuthorization(
                auth_id=secrets.token_hex(8),
                watch_id=w.watch_id,
                entry_id=w.entry_id,
                account_hash=w.account_hash,
                studio_id=w.studio_id,
                benefit_id=w.benefit_id,
                requester_id=requester_id.strip(),
                chat_id=chat_id.strip(),
                start_date=w.start_date,
                end_date=w.end_date,
                weekdays=w.weekdays,
                time_from=w.time_from,
                time_to=w.time_to,
                match_mode=w.match_mode,
                zone_id=w.zone_id,
                max_cost_amount=max_cost_amount,
                authorized_currency=authorized_currency,
                allow_contingent=allow_contingent,
                allow_waiting_list=allow_waiting_list,
                allow_cancel_existing=False,
                max_bookings=1,
                bookings_made=0,
                granted_at=ts,
                expires_at=w.expires_at,
            )
            w.status = WatchStatus.WAITING_FOR_AVAILABILITY
            self._record_activity(
                "auto_book_authorized",
                w,
                f"Autorización anticipada activada (máx {format_decimal_amount(max_cost_amount)} {authorized_currency})",
                now_utc=ts,
            )
            await self._async_save()
            return w

    async def async_revoke_auto_booking(
        self,
        watch_id: str,
        *,
        fallback_mode: WatchMode = WatchMode.NOTIFY_AND_SELECT,
        now_utc: datetime | None = None,
    ) -> AutonomousWatch:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            w = self._watches.get(watch_id.strip())
            if w is None or w.is_terminal:
                raise ValueError(f"Active watch not found: {watch_id}")
            if w.pre_authorization is not None:
                w.pre_authorization.revoked_at = ts
            if w.mode == WatchMode.AUTO_BOOK:
                w.mode = fallback_mode
            self._record_activity(
                "auto_book_revoked",
                w,
                f"Autorización anticipada revocada (modo -> {w.mode.value})",
                now_utc=ts,
            )
            await self._async_save()
            return w

    async def async_cancel(
        self, watch_id: str, *, now_utc: datetime | None = None
    ) -> bool:
        """Cancel a search ONLY (never cancels any real provider booking)."""
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            w = self._watches.get(watch_id.strip())
            if w is None or w.is_terminal:
                return False
            if w.pending_booking is not None or w.status in (
                WatchStatus.BOOKING_IN_PROGRESS,
                WatchStatus.UNKNOWN_RESULT,
            ):
                raise ValueError(
                    "Cannot cancel watch while a booking is in progress or awaiting reconciliation"
                )
            w.status = WatchStatus.CANCELED
            w.finished_reason = "canceled_by_user"
            w.invalidate_selection("invalidated")
            if w.pre_authorization is not None and w.pre_authorization.revoked_at is None:
                w.pre_authorization.revoked_at = ts
            self._record_activity("canceled", w, "Búsqueda cancelada por el usuario", now_utc=ts)
            await self._async_save()
            return True

    async def async_cancel_all(
        self, *, requester_id: str | None = None, now_utc: datetime | None = None
    ) -> list[str]:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            canceled_ids: list[str] = []
            clean_req = requester_id.strip() if requester_id and requester_id.strip() else None
            for w in self._watches.values():
                if w.is_terminal:
                    continue
                if w.pending_booking is not None or w.status in (
                    WatchStatus.BOOKING_IN_PROGRESS,
                    WatchStatus.UNKNOWN_RESULT,
                ):
                    continue
                if clean_req and w.requester_id and w.requester_id.strip() != clean_req:
                    continue
                w.status = WatchStatus.CANCELED
                w.finished_reason = "canceled_by_user"
                w.invalidate_selection("invalidated")
                if w.pre_authorization and w.pre_authorization.revoked_at is None:
                    w.pre_authorization.revoked_at = ts
                canceled_ids.append(w.watch_id)
                self._record_activity("canceled", w, "Búsqueda cancelada", now_utc=ts)
            if canceled_ids:
                await self._async_save()
            return canceled_ids

    async def async_attach_message_id(
        self,
        watch_id: str,
        message_id: str,
        *,
        context_id: str | None = None,
    ) -> bool:
        """Bind an outbound WhatsApp message ID uniquely and immutably to one selection context."""
        mid = message_id.strip() if isinstance(message_id, str) else ""
        if not mid:
            return False
        async with self._lock:
            await self.async_load()
            w = self._watches.get(watch_id.strip())
            if w is None or w.selection_context is None:
                return False

            # Reject duplicate message_id already bound to any context across all watches
            for other in self._watches.values():
                for ctx in (other.selection_context, *other.selection_history):
                    if ctx is not None and ctx.message_id == mid:
                        return False

            if context_id is not None:
                cid = context_id.strip()
                all_ctxs = [
                    ctx
                    for ctx in (w.selection_context, *w.selection_history)
                    if ctx is not None
                ]
                target = next((c for c in all_ctxs if c.context_id == cid), None)
                if target is None or target.message_id is not None:
                    return False
                target.message_id = mid
                await self._async_save()
                return True

            # Without context_id, refuse delayed ack if multiple contexts exist on this watch
            if w.selection_history or w.selection_context.message_id is not None:
                return False
            w.selection_context.message_id = mid
            await self._async_save()
            return True

    async def async_mark_selection_completed(
        self,
        watch_id: str,
        *,
        booking_id: str | None,
        booked_slot: dict[str, Any],
        now_utc: datetime | None = None,
    ) -> None:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            w = self._watches.get(watch_id.strip())
            if w is None:
                return
            w.status = WatchStatus.BOOKED
            w.finished_reason = "booked_via_selection"
            w.booked_booking_id = booking_id
            w.booked_slot = booked_slot
            w.pending_booking = None
            w.invalidate_selection("selected")
            if w.pre_authorization and w.pre_authorization.consumed_at is None:
                w.pre_authorization.bookings_made += 1
                w.pre_authorization.consumed_at = ts
            self._record_activity(
                "booked",
                w,
                "Reserva confirmada vía selección",
                now_utc=ts,
            )
            await self._async_save()

    async def async_mark_selection_declined(
        self,
        watch_id: str,
        *,
        context_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            w = self._watches.get(watch_id.strip())
            if (
                w is None or w.is_terminal or w.pending_booking is not None
                or w.status not in (WatchStatus.AWAITING_SELECTION, WatchStatus.WAITING_FOR_AVAILABILITY)
            ):
                return
            if context_id is not None:
                cid = context_id.strip()
                for ctx in (w.selection_context, *w.selection_history):
                    if ctx is not None and ctx.context_id == cid and ctx.state == "open":
                        ctx.state = "invalidated"
                still_open = any(
                    ctx is not None and ctx.is_open(ts)
                    for ctx in (w.selection_context, *w.selection_history)
                )
                w.status = (
                    WatchStatus.AWAITING_SELECTION if still_open
                    else WatchStatus.WAITING_FOR_AVAILABILITY
                )
            else:
                w.invalidate_selection("invalidated")
                w.status = WatchStatus.WAITING_FOR_AVAILABILITY
            self._record_activity(
                "selection_declined", w, "Opciones descartadas; continúa buscando", now_utc=ts
            )
            await self._async_save()

    async def async_set_status(
        self,
        watch_id: str,
        status: WatchStatus,
        *,
        reason: str | None = None,
        pending_booking: dict[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            w = self._watches.get(watch_id.strip())
            if w is None:
                return
            # Never regress a confirmed BOOKED terminal watch back to a non-booked state
            if w.status == WatchStatus.BOOKED and status != WatchStatus.BOOKED:
                return
            w.status = status
            if reason is not None:
                w.finished_reason = reason
            w.pending_booking = pending_booking
            self._record_activity(status.value, w, reason or status.value, now_utc=ts)
            await self._async_save()

    async def async_reconcile_in_progress(
        self,
        reconcile_bookings: ReconcileBookingsCallback,
        *,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Reconcile without retrying a write, including pending and wait-listed bookings."""
        emitted: list[dict[str, Any]] = []
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            if self.dispatching:
                return emitted

            def due(record: dict[str, Any]) -> bool:
                return (record.get("phase") != "preparing"
                        and record.get("attempts", 0) < 8
                        and ts.timestamp() >= record.get("retry_at", 0))

            in_prog = [w for w in self._watches.values()
                       if w.pending_booking is not None and due(w.pending_booking)]
            direct = self.direct_pending
            if direct is not None and not due(direct):
                direct = None
            if not in_prog and direct is None:
                return emitted
            for record in [*(w.pending_booking for w in in_prog), direct]:
                if record is not None:
                    record["attempts"] = count = record.get("attempts", 0) + 1
                    record["retry_at"] = ts.timestamp() + min(3600, 60 * 2 ** count)
            try:
                fetch = await reconcile_bookings()
            except (HomeAssistantError, TimeoutError, OSError):
                await self._async_save()
                return emitted
            changed = True
            if direct is not None:
                if direct.get("item_type") == "CANCEL":
                    if (fetch.complete and direct.get("booking_id")
                            and not fetch.contains_id(direct["booking_id"], direct.get("numeric_id"))
                            and datetime.fromisoformat(direct["start"]) > ts):
                        direct["clean_reads"] = direct.get("clean_reads", 0) + 1
                        if direct["clean_reads"] >= 2:
                            self.direct_pending = None
                    else:
                        direct["clean_reads"] = 0
                else:
                    outcome, _ = reconcile_pending(fetch, direct, entry_id=self._entry_id,
                                                   account_hash=self._account_hash)
                    direct["phase"] = outcome.value
                    if outcome == BookingOutcome.CONFIRMED:
                        self.direct_pending = None
            for w in in_prog:
                prev_status = w.status
                pb = w.pending_booking
                outcome, matched = (
                    reconcile_pending(
                        fetch,
                        pb,
                        entry_id=self._entry_id,
                        account_hash=self._account_hash,
                    )
                    if isinstance(pb, dict)
                    else (BookingOutcome.UNKNOWN_RESULT, None)
                )
                if outcome == BookingOutcome.CONFIRMED and matched is not None:
                    w.status = WatchStatus.BOOKED
                    w.finished_reason = "reconciled_after_restart"
                    w.booked_booking_id = matched.booking_id
                    w.booked_slot = dict(pb) if isinstance(pb, dict) else None
                    w.pending_booking = None
                    w.invalidate_selection("selected")
                    if w.pre_authorization and w.pre_authorization.consumed_at is None:
                        w.pre_authorization.bookings_made += 1
                        w.pre_authorization.consumed_at = ts
                    msg = f"✅ Reserva confirmada tras comprobación en Mis reservas: {w.label}."
                    self._record_activity("booked", w, msg, now_utc=ts)
                    nrec = self._enqueue_notification(
                        watch=w,
                        event_type=EVENT_WATCH_BOOKED,
                        message_text=msg,
                        now_utc=ts,
                    )
                    emitted.append(
                        {
                            "event_type": EVENT_WATCH_BOOKED,
                            "payload": {
                                "notification_id": nrec.notification_id,
                                "watch_id": w.watch_id,
                                "label": w.label,
                                "entry_id": w.entry_id,
                                "club_name": w.studio_name,
                                "booking_id": matched.booking_id,
                                "requester_id": w.requester_id,
                                "chat_id": w.chat_id,
                                "message_text": msg,
                            },
                        }
                    )
                    changed = True
                elif outcome in (BookingOutcome.WAITING_LIST, BookingOutcome.PENDING):
                    if w.finished_reason == outcome.value and w.status == WatchStatus.ACTION_REQUIRED:
                        continue
                    # Explicit non-confirmed state: NEVER mark booked, KEEP pending_booking
                    w.status = WatchStatus.ACTION_REQUIRED
                    w.finished_reason = outcome.value
                    w.invalidate_selection("invalidated")
                    if w.pre_authorization and w.pre_authorization.consumed_at is None:
                        w.pre_authorization.bookings_made += 1
                        w.pre_authorization.consumed_at = ts
                    label_es = (
                        "en lista de espera"
                        if outcome == BookingOutcome.WAITING_LIST
                        else "pendiente de confirmación"
                    )
                    msg = (
                        f"⏳ La reserva de «{w.label}» aparece {label_es} en Planet Fitness "
                        "(no confirmada). He detenido nuevos intentos para evitar duplicados."
                    )
                    self._record_activity(outcome.value, w, msg, now_utc=ts)
                    nrec = self._enqueue_notification(
                        watch=w,
                        event_type=EVENT_WATCH_ACTION_REQUIRED,
                        message_text=msg,
                        now_utc=ts,
                    )
                    emitted.append(
                        {
                            "event_type": EVENT_WATCH_ACTION_REQUIRED,
                            "payload": {
                                "notification_id": nrec.notification_id,
                                "watch_id": w.watch_id,
                                "label": w.label,
                                "entry_id": w.entry_id,
                                "club_name": w.studio_name,
                                "outcome": outcome.value,
                                "reason": outcome.value,
                                "requester_id": w.requester_id,
                                "chat_id": w.chat_id,
                                "message_text": msg,
                            },
                        }
                    )
                    changed = True
                else:
                    # Indeterminate / canceled / incomplete: NEVER clear pending_booking!
                    w.status = WatchStatus.UNKNOWN_RESULT
                    w.finished_reason = (
                        "canceled_or_not_found"
                        if outcome == BookingOutcome.REJECTED
                        else "interrupted_during_booking"
                    )
                    if prev_status != WatchStatus.UNKNOWN_RESULT:
                        msg = (
                            f"⚠️ No he podido confirmar si Planet Fitness ha registrado la reserva "
                            f"de «{w.label}». He detenido los nuevos intentos para evitar duplicados "
                            "y sigo comprobando Mis reservas."
                        )
                        self._record_activity("unknown_result", w, msg, now_utc=ts)
                        nrec = self._enqueue_notification(
                            watch=w,
                            event_type=EVENT_WATCH_UNKNOWN_RESULT,
                            message_text=msg,
                            now_utc=ts,
                        )
                        emitted.append(
                            {
                                "event_type": EVENT_WATCH_UNKNOWN_RESULT,
                                "payload": {
                                    "notification_id": nrec.notification_id,
                                    "watch_id": w.watch_id,
                                    "label": w.label,
                                    "entry_id": w.entry_id,
                                    "club_name": w.studio_name,
                                    "reason": w.finished_reason,
                                    "requester_id": w.requester_id,
                                    "chat_id": w.chat_id,
                                    "message_text": msg,
                                },
                            }
                        )
                        changed = True
            if changed:
                await self._async_save()
            return emitted

    async def async_find_open_selections(
        self,
        *,
        chat_id: str,
        quoted_message_id: str | None = None,
        reference: str | None = None,
        now_utc: datetime | None = None,
    ) -> list[AutonomousWatch]:
        """Return watch views bound to exact open selection contexts (never cross-falling back)."""
        async with self._lock:
            await self.async_load()
            ts = now_utc or datetime.now(UTC)
            clean_chat = chat_id.strip()
            if not clean_chat:
                return []

            # Empty quoted_message_id string signals unrecoverable quote -> never fallback!
            if quoted_message_id is not None and not quoted_message_id.strip():
                return []
            clean_quote = quoted_message_id.strip() if quoted_message_id is not None else None
            clean_ref = reference.strip().upper() if reference is not None else None
            if reference is not None and not clean_ref:
                return []

            matched_pairs: list[tuple[AutonomousWatch, SelectionContext]] = []
            for w in self._watches.values():
                if w.status != WatchStatus.AWAITING_SELECTION or w.expires_at <= ts:
                    continue
                if w.pending_booking is not None:
                    continue
                if w.entry_id != self._entry_id or w.studio_id != self._studio_id:
                    continue
                if not self._account_hash or w.account_hash != self._account_hash:
                    continue
                if not w.chat_id or w.chat_id.strip() != clean_chat:
                    continue

                for ctx in (w.selection_context, *w.selection_history):
                    if ctx is None or not ctx.is_open(ts) or not ctx.belongs_to(w):
                        continue
                    if clean_quote is not None and ctx.message_id != clean_quote:
                        continue
                    if clean_ref is not None and ctx.reference.upper() != clean_ref:
                        continue
                    matched_pairs.append((w, ctx))

            if (clean_quote or clean_ref) and len(matched_pairs) != 1:
                return []
            matched_pairs.sort(key=lambda pair: pair[1].presented_at, reverse=True)
            return [
                replace(w, selection_context=ctx)
                for w, ctx in matched_pairs
            ]

    async def async_evaluate(
        self,
        avail_by_benefit: dict[int, BenefitAvailability],
        *,
        now_local: datetime,
        now_utc: datetime,
        club_name: str,
        entry_id: str | None,
        next_booking_start: datetime | None = None,
        next_check_at: datetime | None = None,
        allow_booking_writes: bool = True,
        allow_auto_booking: bool = False,
        allow_contingent_booking: bool = False,
        auto_book_callback: AutoBookCallback | None = None,
        reconcile_bookings: ReconcileBookingsCallback | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate all active watches locally against shared availability (zero LLM).

        Returns a list of ``{"event_type": str, "payload": dict}`` events ready to fire
        on Home Assistant's event bus (and backwards-compatible with 0.4.0 event payloads).
        """
        events: list[dict[str, Any]] = []
        if reconcile_bookings is not None:
            events.extend(
                await self.async_reconcile_in_progress(
                    reconcile_bookings, now_utc=now_utc
                )
            )

        auto_book_candidates: list[
            tuple[AutonomousWatch, BenefitAvailability, AppointmentSlot]
        ] = []
        claimed_slot_keys: set[str] = set()

        async with self._lock:
            await self.async_load()
            expired_ev = self._expire_due_watches(now_utc)
            events.extend(expired_ev)
            changed = bool(expired_ev)

            for watch in list(self._watches.values()):
                if not watch.is_running:
                    continue
                if (
                    watch.pending_booking is not None
                    or watch.status
                    in (
                        WatchStatus.BOOKING_IN_PROGRESS,
                        WatchStatus.UNKNOWN_RESULT,
                    )
                ):
                    continue

                watch.last_checked_at = now_utc
                watch.next_check_at = next_check_at
                changed = True

                # Skip watches whose entire date window is still beyond the queryable horizon
                max_queryable_day = now_local.date() + timedelta(
                    days=MAX_HORIZON_DAYS - 1
                )
                if watch.start_date > max_queryable_day:
                    watch.status = WatchStatus.WAITING_FOR_AVAILABILITY
                    continue

                all_matching: list[tuple[BenefitAvailability, AppointmentSlot]] = []
                new_matching: list[tuple[BenefitAvailability, AppointmentSlot]] = []
                active_keys: set[str] = set()

                for avail in avail_by_benefit.values():
                    if (
                        watch.benefit_id is not None
                        and avail.benefit_id != watch.benefit_id
                    ):
                        continue
                    if (
                        watch.service_duration_minutes is None
                        and avail.duration_minutes is not None
                    ):
                        watch.service_duration_minutes = avail.duration_minutes
                        watch.service_name = watch.service_name or avail.benefit_name
                        watch.expires_at = min(watch.expires_at, compute_watch_expiry(
                            end_date=watch.end_date,
                            time_from=watch.time_from,
                            time_to=watch.time_to,
                            zone_id=watch.zone_id,
                            match_mode=watch.match_mode,
                            service_duration_minutes=watch.service_duration_minutes,
                            min_lead_minutes=watch.min_lead_minutes,
                            now_utc=now_utc,
                        ))
                    for slot in avail.slots:
                        if (slot.start <= now_local + timedelta(minutes=watch.min_lead_minutes) or slot.already_booked or not slot.bookable or slot.on_waiting_list):
                            continue
                        if watch.matches_slot(
                            slot, next_booking_start=next_booking_start
                        ):
                            active_keys.add(slot.stable_key)
                            all_matching.append((avail, slot))
                            if slot.stable_key not in watch.notified_keys:
                                new_matching.append((avail, slot))

                watch.matches_count = len(all_matching)
                pruned_notified = {
                    k
                    for k in watch.notified_keys
                    if k in active_keys
                    or (":err:" in k and k.split(":err:", 1)[0] in active_keys)
                }
                if pruned_notified != watch.notified_keys:
                    watch.notified_keys = pruned_notified

                if not all_matching:
                    if watch.status not in (
                        WatchStatus.AWAITING_SELECTION,
                        WatchStatus.ACTION_REQUIRED,
                    ):
                        watch.status = WatchStatus.WAITING_FOR_AVAILABILITY
                    continue

                ranked_all = watch.rank_slots(all_matching)
                ranked_new = watch.rank_slots(new_matching)

                # --- AUTO_BOOK MODE ---
                if watch.mode == WatchMode.AUTO_BOOK:
                    best_avail, best_slot = ranked_all[0]
                    if (self.closing or self.dispatching or self.direct_pending is not None
                            or any(w.pending_booking is not None for w in self._watches.values())
                            or best_slot.stable_key in claimed_slot_keys):
                        # Another watch already claimed this exact slot in this cycle
                        continue
                    pre_auth = watch.pre_authorization
                    if pre_auth is None:
                        ok_auth, auth_err = False, "missing_pre_authorization"
                    else:
                        ok_auth, auth_err = pre_auth.check_valid(
                            now_utc=now_utc,
                            entry_id=entry_id or watch.entry_id,
                            account_hash=self._account_hash,
                            studio_id=watch.studio_id,
                            benefit_id=best_avail.benefit_id,
                            pricing=best_avail.pricing,
                            allow_entry_booking_writes=allow_booking_writes,
                            allow_entry_auto_booking=allow_auto_booking,
                            allow_entry_contingent=allow_contingent_booking,
                            requester_id=watch.requester_id,
                            chat_id=watch.chat_id,
                            slot=best_slot,
                        )
                    if not ok_auth:
                        # Notify ONCE per (slot_key, auth_err) so changed pricing/conditions re-alert
                        action_key = f"{best_slot.stable_key}:err:{auth_err}"
                        if action_key not in watch.notified_keys:
                            watch.notified_keys.add(action_key)
                            watch.status = WatchStatus.ACTION_REQUIRED
                            watch.last_notified_at = now_utc
                            tz = parse_zone(watch.zone_id)
                            st_l = best_slot.start.astimezone(tz)
                            en_l = best_slot.end.astimezone(tz)
                            msg = (
                                f"⚠️ Cita detectada para '{watch.label}' "
                                f"({_format_date_es(st_l.date())} {st_l.strftime('%H:%M')}-{en_l.strftime('%H:%M')}), "
                                f"pero la reserva automática se ha bloqueado ({auth_err}): "
                                f"{_format_price_spanish(best_avail.pricing)}."
                            )
                            self._record_activity(
                                "action_required", watch, msg, now_utc=now_utc
                            )
                            nrec = self._enqueue_notification(
                                watch=watch,
                                event_type=EVENT_WATCH_ACTION_REQUIRED,
                                message_text=msg,
                                now_utc=now_utc,
                            )
                            events.append(
                                {
                                    "event_type": EVENT_WATCH_ACTION_REQUIRED,
                                    "payload": {
                                        "notification_id": nrec.notification_id,
                                        "watch_id": watch.watch_id,
                                        "label": watch.label,
                                        "entry_id": entry_id,
                                        "club_name": club_name,
                                        "benefit_id": best_avail.benefit_id,
                                        "service_name": best_avail.benefit_name,
                                        "start": best_slot.start.isoformat(),
                                        "end": best_slot.end.isoformat(),
                                        "pricing": best_avail.pricing.as_dict(),
                                        "reason": auth_err,
                                        "booking_url": best_avail.booking_url,
                                        "requester_id": watch.requester_id,
                                        "chat_id": watch.chat_id,
                                        "message_text": msg,
                                    },
                                }
                            )
                        continue

                    if auto_book_callback is not None:
                        # Persist BOOKING_IN_PROGRESS + full evidence *before* provider write!
                        claimed_slot_keys.add(best_slot.stable_key)
                        watch.status = WatchStatus.BOOKING_IN_PROGRESS
                        watch.pending_booking = {
                            "phase": "preparing",
                            "entry_id": entry_id or watch.entry_id,
                            "account_hash": self._account_hash,
                            "studio_id": best_slot.studio_id,
                            "benefit_id": best_avail.benefit_id,
                            "resource_ids": list(best_slot.resource_ids),
                            "item_type": "APPOINTMENT",
                            "title": best_avail.benefit_name,
                            "slot_key": best_slot.stable_key,
                            "service_name": best_avail.benefit_name,
                            "start": best_slot.start.isoformat(),
                            "end": best_slot.end.isoformat(),
                            "raw_start": best_slot.raw_start,
                            "raw_end": best_slot.raw_end,
                            "exclude_booking_ids": [],
                        }
                        auto_book_candidates.append((watch, best_avail, best_slot))
                    continue

                # --- NOTIFY_ONLY / NOTIFY_AND_SELECT / BETTER_SLOT ---
                if not ranked_new:
                    continue

                tz = parse_zone(watch.zone_id)
                first_avail, first_slot = ranked_new[0]
                for _, s in ranked_new:
                    watch.notified_keys.add(s.stable_key)
                watch.last_notified_at = now_utc

                # Freeze numbered options without mutating any still-open previous list
                presented_opts: list[PresentedOption] = []
                for idx, (av, sl) in enumerate(ranked_new[:10], start=1):
                    st_l = sl.start.astimezone(tz)
                    en_l = sl.end.astimezone(tz)
                    presented_opts.append(
                        PresentedOption(
                            index=idx,
                            slot_key=sl.stable_key,
                            benefit_id=av.benefit_id,
                            service_name=av.benefit_name,
                            start=sl.start.isoformat(),
                            end=sl.end.isoformat(),
                            raw_start=sl.raw_start,
                            raw_end=sl.raw_end,
                            local_time_label=f"{st_l.strftime('%H:%M')}-{en_l.strftime('%H:%M')}",
                            local_date_label=_format_date_es(st_l.date()),
                            pricing=av.pricing.as_dict(),
                            resource_ids=list(sl.resource_ids),
                        )
                    )

                conditions = [_format_price_spanish(av.pricing) for av, _ in ranked_new[:10]]
                selection_ctx_id: str | None = None
                offer_ref: str | None = None
                sel_expires = min(
                    now_utc + timedelta(minutes=DEFAULT_SELECTION_TTL_MINUTES),
                    watch.expires_at,
                    min(sl.start.astimezone(UTC) for _, sl in ranked_new[:10])
                    - timedelta(minutes=watch.min_lead_minutes),
                )
                if watch.mode in (WatchMode.NOTIFY_AND_SELECT, WatchMode.BETTER_SLOT):
                    if watch.selection_context is not None:
                        watch.selection_history.append(watch.selection_context)
                        watch.selection_history = watch.selection_history[-5:]
                    offer_ref = self._allocate_offer_reference()
                    ctx = SelectionContext(
                        context_id=secrets.token_hex(6),
                        watch_id=watch.watch_id,
                        chat_id=watch.chat_id or "",
                        requester_id=watch.requester_id or "",
                        options=presented_opts,
                        presented_at=now_utc,
                        expires_at=sel_expires,
                        conditions_summary=" / ".join(dict.fromkeys(conditions)),
                        state="open",
                        reference=offer_ref,
                        account_hash=self._account_hash,
                    )
                    watch.selection_context = ctx
                    selection_ctx_id = ctx.context_id
                    watch.status = WatchStatus.AWAITING_SELECTION
                else:
                    watch.status = WatchStatus.MATCHES_FOUND

                msg_text = _build_selection_message(
                    watch, presented_opts, conditions, reference=offer_ref
                )
                self._record_activity(
                    "matches_found",
                    watch,
                    f"{len(presented_opts)} cita(s) disponible(s) — {presented_opts[0].local_date_label} {presented_opts[0].local_time_label}",
                    now_utc=now_utc,
                )
                nrec = self._enqueue_notification(
                    watch=watch,
                    event_type=EVENT_WATCH_MATCHED,
                    message_text=msg_text,
                    now_utc=now_utc,
                    expires_at=sel_expires,
                    selection_context_id=selection_ctx_id,
                    reference=offer_ref,
                    slot_keys=tuple(o.slot_key for o in presented_opts),
                )
                events.append(
                    {
                        "event_type": EVENT_WATCH_MATCHED,
                        "payload": {
                            "notification_id": nrec.notification_id,
                            "watch_id": watch.watch_id,
                            "label": watch.label,
                            "mode": watch.mode.value,
                            "entry_id": entry_id,
                            "club_name": club_name,
                            "benefit_id": first_avail.benefit_id,
                            "service_name": first_avail.benefit_name,
                            "slot_key": first_slot.stable_key,
                            "start": first_slot.start.isoformat(),
                            "end": first_slot.end.isoformat(),
                            "booking_url": first_avail.booking_url,
                            "pricing": first_avail.pricing.as_dict(),
                            "slots_count": len(presented_opts),
                            "selection_context_id": selection_ctx_id,
                            "reference": offer_ref,
                            "requester_id": watch.requester_id,
                            "chat_id": watch.chat_id,
                            "message_text": msg_text,
                            "slots": [o.as_dict() for o in presented_opts],
                        },
                    }
                )

            if changed or auto_book_candidates:
                self._expire_due_notifications(now_utc)
                try:
                    await self._async_save()
                except Exception:
                    # If persistence fails BEFORE any write, revert in-memory BOOKING_IN_PROGRESS
                    # and refuse to dispatch any provider write (fail-closed D18).
                    for watch, _, _ in auto_book_candidates:
                        w = self._watches.get(watch.watch_id)
                        if w is not None:
                            w.status = WatchStatus.WAITING_FOR_AVAILABILITY
                            w.pending_booking = None
                    raise

        # Execute AUTO_BOOK writes outside the watch store lock to prevent deadlocks
        for watch, avail, slot in auto_book_candidates:
            assert auto_book_callback is not None
            try:
                res = await auto_book_callback(watch, avail, slot)
            except SlotUnavailableBeforeBookingError:
                async with self._lock:
                    w = self._watches.get(watch.watch_id)
                    if w is not None:
                        w.pending_booking = None
                        w.status = WatchStatus.WAITING_FOR_AVAILABILITY
                        self._record_activity(
                            "slot_vanished_before_book",
                            w,
                            "El hueco desapareció antes de reservar; continúa buscando",
                            now_utc=now_utc,
                        )
                        await self._async_save()
                continue
            except PreWriteValidationError:
                err_text = "Revisa las condiciones y la autorización"
                async with self._lock:
                    w = self._watches.get(watch.watch_id)
                    if w is not None:
                        w.pending_booking = None
                        w.status = WatchStatus.ACTION_REQUIRED
                        w.finished_reason = f"pre_write_blocked:{err_text[:120]}"
                        msg = (
                            f"⚠️ Reserva automática de «{w.label}» bloqueada antes de enviar "
                            f"al proveedor ({err_text})."
                        )
                        self._record_activity("action_required", w, msg, now_utc=now_utc)
                        nrec = self._enqueue_notification(
                            watch=w,
                            event_type=EVENT_WATCH_ACTION_REQUIRED,
                            message_text=msg,
                            now_utc=now_utc,
                        )
                        events.append(
                            {
                                "event_type": EVENT_WATCH_ACTION_REQUIRED,
                                "payload": {
                                    "notification_id": nrec.notification_id,
                                    "watch_id": w.watch_id,
                                    "label": w.label,
                                    "entry_id": entry_id,
                                    "club_name": club_name,
                                    "reason": err_text,
                                    "requester_id": w.requester_id,
                                    "chat_id": w.chat_id,
                                    "message_text": msg,
                                },
                            }
                        )
                        await self._async_save()
                continue
            except asyncio.CancelledError:
                # Task canceled mid-write: keep pending_booking and block retries!
                w = self._watches.get(watch.watch_id)
                if w is not None:
                    w.status = WatchStatus.UNKNOWN_RESULT
                    w.finished_reason = "task_canceled_during_booking"
                raise
            except Exception:
                err_text = "post_dispatch_failure"
                # Conservative fail-closed: an arbitrary exception may have occurred AFTER POST!
                # NEVER clear pending_booking and NEVER allow automatic retries on subsequent polls!
                async with self._lock:
                    w = self._watches.get(watch.watch_id)
                    if w is not None:
                        w.status = WatchStatus.UNKNOWN_RESULT
                        w.finished_reason = f"post_write_error:{err_text[:120]}"
                        msg = (
                            f"⚠️ No he podido confirmar si Planet Fitness ha registrado la reserva "
                            f"de «{w.label}». He detenido los nuevos intentos para evitar duplicados "
                            "y sigo comprobando Mis reservas."
                        )
                        self._record_activity(
                            "unknown_result", w, msg, now_utc=now_utc
                        )
                        nrec = self._enqueue_notification(
                            watch=w,
                            event_type=EVENT_WATCH_UNKNOWN_RESULT,
                            message_text=msg,
                            now_utc=now_utc,
                        )
                        events.append(
                            {
                                "event_type": EVENT_WATCH_UNKNOWN_RESULT,
                                "payload": {
                                    "notification_id": nrec.notification_id,
                                    "watch_id": w.watch_id,
                                    "label": w.label,
                                    "entry_id": entry_id,
                                    "club_name": club_name,
                                    "reason": err_text,
                                    "requester_id": w.requester_id,
                                    "chat_id": w.chat_id,
                                    "message_text": msg,
                                },
                            }
                        )
                        await self._async_save()
                continue

            outcome = str(res.get("outcome") or "")
            confirmed = bool(res.get("confirmed"))
            async with self._lock:
                w = self._watches.get(watch.watch_id)
                if w is None:
                    continue
                if confirmed and outcome in ("confirmed", "already_exists"):
                    w.pending_booking = None
                    w.status = WatchStatus.BOOKED
                    w.finished_reason = outcome
                    w.booked_booking_id = res.get("booking_id")
                    w.booked_slot = {
                        "benefit_id": avail.benefit_id,
                        "service_name": avail.benefit_name,
                        "start": slot.start.isoformat(),
                        "end": slot.end.isoformat(),
                    }
                    if w.pre_authorization is not None:
                        w.pre_authorization.bookings_made += 1
                        w.pre_authorization.consumed_at = now_utc
                    msg = _build_booked_message(w, avail, slot)
                    self._record_activity("booked", w, msg, now_utc=now_utc)
                    nrec = self._enqueue_notification(
                        watch=w,
                        event_type=EVENT_WATCH_BOOKED,
                        message_text=msg,
                        now_utc=now_utc,
                    )
                    events.append(
                        {
                            "event_type": EVENT_WATCH_BOOKED,
                            "payload": {
                                "notification_id": nrec.notification_id,
                                "watch_id": w.watch_id,
                                "label": w.label,
                                "entry_id": entry_id,
                                "club_name": club_name,
                                "benefit_id": avail.benefit_id,
                                "service_name": avail.benefit_name,
                                "booking_id": w.booked_booking_id,
                                "outcome": outcome,
                                "start": slot.start.isoformat(),
                                "end": slot.end.isoformat(),
                                "pricing": avail.pricing.as_dict(),
                                "requester_id": w.requester_id,
                                "chat_id": w.chat_id,
                                "message_text": msg,
                            },
                        }
                    )
                elif outcome in ("pending", "waiting_list"):
                    # Keep pending_booking & consume pre_auth so no 2nd booking fires!
                    if w.pre_authorization is not None and w.pre_authorization.consumed_at is None:
                        w.pre_authorization.bookings_made += 1
                        w.pre_authorization.consumed_at = now_utc
                    w.status = WatchStatus.ACTION_REQUIRED
                    w.finished_reason = outcome
                    label_es = (
                        "en lista de espera"
                        if outcome == "waiting_list"
                        else "pendiente de confirmación"
                    )
                    msg = (
                        f"⏳ La solicitud de «{w.label}» ha quedado {label_es} en Planet Fitness "
                        "(no confirmada). He detenido nuevos intentos."
                    )
                    self._record_activity(outcome, w, msg, now_utc=now_utc)
                    nrec = self._enqueue_notification(
                        watch=w,
                        event_type=EVENT_WATCH_ACTION_REQUIRED,
                        message_text=msg,
                        now_utc=now_utc,
                    )
                    events.append(
                        {
                            "event_type": EVENT_WATCH_ACTION_REQUIRED,
                            "payload": {
                                "notification_id": nrec.notification_id,
                                "watch_id": w.watch_id,
                                "label": w.label,
                                "entry_id": entry_id,
                                "club_name": club_name,
                                "outcome": outcome,
                                "reason": outcome,
                                "requester_id": w.requester_id,
                                "chat_id": w.chat_id,
                                "message_text": msg,
                            },
                        }
                    )
                elif outcome == "rejected":
                    # Explicit rejection verified against complete list -> safe to clear pending_booking
                    w.pending_booking = None
                    w.status = WatchStatus.ACTION_REQUIRED
                    w.finished_reason = str(res.get("reason") or "rejected")
                    msg = (
                        f"⚠️ Planet Fitness rechazó la reserva automática de «{w.label}» "
                        f"({w.finished_reason})."
                    )
                    self._record_activity("booking_failed", w, msg, now_utc=now_utc)
                    nrec = self._enqueue_notification(
                        watch=w,
                        event_type=EVENT_WATCH_BOOKING_FAILED,
                        message_text=msg,
                        now_utc=now_utc,
                    )
                    events.append(
                        {
                            "event_type": EVENT_WATCH_BOOKING_FAILED,
                            "payload": {
                                "notification_id": nrec.notification_id,
                                "watch_id": w.watch_id,
                                "label": w.label,
                                "entry_id": entry_id,
                                "club_name": club_name,
                                "outcome": outcome,
                                "reason": w.finished_reason,
                                "requester_id": w.requester_id,
                                "chat_id": w.chat_id,
                                "message_text": msg,
                            },
                        }
                    )
                else:
                    # unknown_result or unrecognized outcome: KEEP pending_booking & halt writes!
                    w.status = WatchStatus.UNKNOWN_RESULT
                    w.finished_reason = str(res.get("reason") or "unknown_result")
                    msg = (
                        f"⚠️ No he podido confirmar si Planet Fitness ha registrado la reserva "
                        f"de «{w.label}». He detenido los nuevos intentos para evitar duplicados "
                        "y estoy comprobando Mis reservas."
                    )
                    self._record_activity("unknown_result", w, msg, now_utc=now_utc)
                    nrec = self._enqueue_notification(
                        watch=w,
                        event_type=EVENT_WATCH_UNKNOWN_RESULT,
                        message_text=msg,
                        now_utc=now_utc,
                    )
                    events.append(
                        {
                            "event_type": EVENT_WATCH_UNKNOWN_RESULT,
                            "payload": {
                                "notification_id": nrec.notification_id,
                                "watch_id": w.watch_id,
                                "label": w.label,
                                "entry_id": entry_id,
                                "club_name": club_name,
                                "reason": w.finished_reason,
                                "requester_id": w.requester_id,
                                "chat_id": w.chat_id,
                                "message_text": msg,
                            },
                        }
                    )
                await self._async_save()

        return events
