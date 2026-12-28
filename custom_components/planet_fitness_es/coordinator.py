"""Independent DataUpdateCoordinators, lossless cooldown alert queue, and watches."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    PlanetFitnessAuthError,
    PlanetFitnessClient,
    PlanetFitnessError,
    PlanetFitnessPermissionError,
    PlanetFitnessRateLimitError,
)
from .confirmations import ConfirmationStore
from .const import (
    ALERT_MODE_ANY,
    ALERT_MODE_BEFORE_NEXT_BOOKING,
    ALERT_MODE_BEST_ONLY,
    ALERT_MODE_NEXT_DAYS,
    ALERT_MODES,
    ALL_WEEKDAYS,
    AUTH_MODE_MEMBER,
    CONF_ADAPTIVE_POLLING,
    CONF_ALERT_COOLDOWN_MINUTES,
    CONF_ALERT_GROUP_SLOTS,
    CONF_ALERT_MAX_DAYS,
    CONF_ALERT_MODE,
    CONF_ALLOW_AUTO_BOOKING,
    CONF_ALLOW_BOOKING_WRITES,
    CONF_ALLOW_CONTINGENT_BOOKING,
    CONF_AUTH_MODE,
    CONF_BENEFIT_IDS,
    CONF_BOOKINGS_SCAN_INTERVAL,
    CONF_CLUB_SCAN_INTERVAL,
    CONF_COURSES_SCAN_INTERVAL,
    CONF_CUTS_SCAN_INTERVAL,
    CONF_CUTS_TIME_FROM,
    CONF_CUTS_TIME_TO,
    CONF_CUTS_WEEKDAYS,
    CONF_ENABLE_ALERTS,
    CONF_ENABLE_ATTENDANCE,
    CONF_HORIZON_DAYS,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    DEFAULT_ALERT_COOLDOWN_MINUTES,
    DEFAULT_ALERT_GROUP_SLOTS,
    DEFAULT_ALERT_MAX_DAYS,
    DEFAULT_ALERT_MODE,
    DEFAULT_ATTENDANCE_SCAN_INTERVAL,
    DEFAULT_BOOKINGS_SCAN_INTERVAL,
    DEFAULT_CLUB_SCAN_INTERVAL,
    DEFAULT_COURSES_SCAN_INTERVAL,
    DEFAULT_CUTS_SCAN_INTERVAL,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DEFAULT_HORIZON_DAYS,
    DEFAULT_TIMEZONE,
    DOMAIN,
    EVENT_SLOT_AVAILABLE,
    EVENT_WATCH_MATCHED,
    MAX_PERSISTED_SLOT_KEYS,
    STATIC_CACHE_TTL_HOURS,
)
from .hours import build_club_hours
from .models import (
    AppointmentSlot,
    AttendanceSummary,
    BenefitAvailability,
    BookingStatus,
    ClubSnapshot,
    CourseSession,
    MemberBooking,
    MembershipSummary,
    SlotAvailabilityStatus,
    SlotFilter,
    parse_zone,
)
from .trend import (
    OccupancySample,
    OccupancyTrend,
    TrendResult,
    measure_occupancy_trend,
    prune_samples,
)
from .watches import AutoBookCallback, WatchManager

_LOGGER = logging.getLogger(__name__)
_SLOT_STORE_VERSION = 1
_MAX_UNGROUPED_EVENTS_PER_POLL = 10

type PlanetFitnessConfigEntry = ConfigEntry[PlanetFitnessRuntimeData]


class _BasePFCoordinator[T](DataUpdateCoordinator[T]):
    """Shared error mapping and last-successful-update tracking."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
        name: str,
        interval_minutes: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{name}",
            update_interval=timedelta(minutes=interval_minutes),
        )
        self.client = client
        self.last_successful_update: datetime | None = None
        self.last_error_code: str | None = None
        self._rate_limit_until: datetime | None = None

    async def _async_update_data(self) -> T:
        now = dt_util.utcnow()
        if self._rate_limit_until is not None and now < self._rate_limit_until:
            remaining = max(1.0, (self._rate_limit_until - now).total_seconds())
            raise UpdateFailed(
                f"Rate limit cooldown active ({int(remaining)}s remaining)",
                retry_after=remaining,
            )
        try:
            data = await self._fetch()
        except PlanetFitnessAuthError as err:
            self.last_error_code = "auth_failed"
            raise ConfigEntryAuthFailed(str(err)) from err
        except PlanetFitnessPermissionError as err:
            self.last_error_code = "forbidden"
            raise UpdateFailed(f"Permission denied: {err}") from err
        except PlanetFitnessRateLimitError as err:
            self.last_error_code = "rate_limited"
            if err.retry_after is not None:
                self._rate_limit_until = now + timedelta(seconds=err.retry_after)
            raise UpdateFailed(str(err), retry_after=err.retry_after) from err
        except PlanetFitnessError as err:
            self.last_error_code = "api_error"
            raise UpdateFailed(str(err)) from err

        self.last_successful_update = dt_util.utcnow()
        self.last_error_code = None
        self._rate_limit_until = None
        return data

    async def _fetch(self) -> T:
        raise NotImplementedError


class ClubCoordinator(_BasePFCoordinator[ClubSnapshot]):
    """Coordinator for studio details, opening hours, occupancy, and membership."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
    ) -> None:
        interval = int(
            entry.options.get(CONF_CLUB_SCAN_INTERVAL, DEFAULT_CLUB_SCAN_INTERVAL)
        )
        super().__init__(hass, entry, client, "club", interval)
        self.studio_id = int(entry.data[CONF_STUDIO_ID])
        self._occupancy_samples: list[OccupancySample] = []
        self.occupancy_trend: TrendResult | None = None
        self.last_occupancy_measurement_at: datetime | None = None
        self._cached_membership: MembershipSummary | None = None
        self._membership_fetched_at: datetime | None = None

    async def _fetch(self) -> ClubSnapshot:
        detail = await self.client.async_get_studio_detail(self.studio_id)
        hours = build_club_hours(detail.opening_hours, detail.closing_periods)
        now_local = dt_util.now(parse_zone(detail.zone_id))
        club_open = hours.is_open_at(now_local) if detail.opening_hours else None

        occupancy = await self.client.async_get_occupancy(
            self.studio_id, zone_id=detail.zone_id, club_open=club_open
        )
        now_utc = dt_util.utcnow()
        if (
            occupancy.revealed
            and occupancy.current_percentage is not None
            and club_open is not False
        ):
            self.last_occupancy_measurement_at = occupancy.measured_at or now_utc
            now_mono = time.monotonic()
            self._occupancy_samples.append(
                OccupancySample(at=now_mono, percentage=occupancy.current_percentage)
            )
            self._occupancy_samples = prune_samples(
                self._occupancy_samples, now_mono
            )
            prev = (
                self.occupancy_trend.direction
                if self.occupancy_trend is not None
                else OccupancyTrend.STEADY
            )
            self.occupancy_trend = measure_occupancy_trend(
                self._occupancy_samples, previous=prev
            )
        else:
            self.occupancy_trend = None

        membership = self._cached_membership
        if self.client.is_member_mode and (
            self._membership_fetched_at is None
            or now_utc - self._membership_fetched_at
            >= timedelta(hours=STATIC_CACHE_TTL_HOURS)
        ):
            try:
                membership = await self.client.async_get_membership_summary()
            except PlanetFitnessError as err:
                _LOGGER.debug("Optional membership summary skipped: %s", err)
            else:
                self._cached_membership = membership
                self._membership_fetched_at = now_utc

        return ClubSnapshot(
            detail=detail,
            occupancy=occupancy,
            checked_at=now_utc,
            membership=membership,
        )


class CutsCoordinator(_BasePFCoordinator[dict[int, BenefitAvailability]]):
    """Coordinator for PF Cuts availability with lossless cooldown alert queue."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
        club_coordinator: ClubCoordinator,
        bookings_coordinator: BookingsCoordinator | None = None,
        watches: WatchManager | None = None,
    ) -> None:
        interval = int(
            entry.options.get(CONF_CUTS_SCAN_INTERVAL, DEFAULT_CUTS_SCAN_INTERVAL)
        )
        super().__init__(hass, entry, client, "cuts", interval)
        self._base_interval_minutes = interval
        self.adaptive_polling = bool(entry.options.get(CONF_ADAPTIVE_POLLING, True))
        self.enable_alerts = bool(entry.options.get(CONF_ENABLE_ALERTS, True))
        self._auto_book_callback: AutoBookCallback | None = None
        self.studio_id = int(entry.data[CONF_STUDIO_ID])
        self.studio_name = str(
            entry.data.get(CONF_STUDIO_NAME, f"Club {self.studio_id}")
        )
        self.zone_id = str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE))
        self.benefit_ids: list[int] = [
            int(b) for b in entry.data.get(CONF_BENEFIT_IDS, [])
        ]
        self.horizon_days = int(
            entry.options.get(CONF_HORIZON_DAYS, DEFAULT_HORIZON_DAYS)
        )
        raw_days = entry.options.get(CONF_CUTS_WEEKDAYS, list(ALL_WEEKDAYS))
        valid_days = tuple(d for d in raw_days if d in ALL_WEEKDAYS) or ALL_WEEKDAYS
        self.slot_filter = SlotFilter(
            weekdays=valid_days,
            time_from=str(
                entry.options.get(CONF_CUTS_TIME_FROM, DEFAULT_CUTS_TIME_FROM)
            ),
            time_to=str(entry.options.get(CONF_CUTS_TIME_TO, DEFAULT_CUTS_TIME_TO)),
        )
        raw_mode = str(entry.options.get(CONF_ALERT_MODE, DEFAULT_ALERT_MODE))
        self.alert_mode: str = (
            raw_mode if raw_mode in ALERT_MODES else DEFAULT_ALERT_MODE
        )
        self.alert_cooldown_minutes: int = max(
            0,
            int(
                entry.options.get(
                    CONF_ALERT_COOLDOWN_MINUTES, DEFAULT_ALERT_COOLDOWN_MINUTES
                )
            ),
        )
        self.alert_max_days: int = max(
            1,
            min(
                28,
                int(entry.options.get(CONF_ALERT_MAX_DAYS, DEFAULT_ALERT_MAX_DAYS)),
            ),
        )
        self.alert_group_slots: bool = bool(
            entry.options.get(CONF_ALERT_GROUP_SLOTS, DEFAULT_ALERT_GROUP_SLOTS)
        )

        self._club_coordinator = club_coordinator
        self._bookings_coordinator = bookings_coordinator
        self._watches = watches
        self._store: Store[dict[str, Any]] = Store(
            hass, _SLOT_STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.cuts_slots"
        )
        self._store_loaded = False
        self._initialized = False
        # Distinct sets: notified_keys (already alerted/baselined) vs pending_keys (held by cooldown)
        self._notified_keys: set[str] = set()
        self._pending_keys: set[str] = set()
        self._stored_filter_signature: str | None = None
        self._known_dates: dict[str, set[str]] = {}
        self._last_alert_at: dict[str, datetime] = {}
        self._benefit_names: dict[int, str] = {}
        self._unsub_cooldown_wakeup: CALLBACK_TYPE | None = None
        self.raw_data: dict[int, BenefitAvailability] = {}

    @property
    def pending_notification_count(self) -> int:
        """Number of currently available slots waiting for cooldown to finish."""
        return len(self._pending_keys)

    @property
    def effective_poll_interval_minutes(self) -> int:
        """Current effective polling interval in minutes (adaptive or configured)."""
        if self.update_interval is None:
            return self._base_interval_minutes
        return max(1, int(self.update_interval.total_seconds() // 60))

    def set_auto_book_callback(self, callback_fn: AutoBookCallback | None) -> None:
        """Inject lock-protected auto-booking executor (avoids circular imports)."""
        self._auto_book_callback = callback_fn

    def refresh_adaptive_interval(self, now_local: datetime | None = None) -> int:
        """Adjust coordinator update_interval based on active watch proximity."""
        if self._watches is None:
            return self._base_interval_minutes
        local_dt = now_local or dt_util.now(parse_zone(self.zone_id))
        mins = self._watches.recommended_poll_interval_minutes(
            local_dt,
            default_interval=self._base_interval_minutes,
            adaptive_enabled=self.adaptive_polling,
        )
        new_delta = timedelta(minutes=mins)
        if self.update_interval != new_delta:
            self.update_interval = new_delta
        return mins

    async def async_trigger_watch_check_if_stale(self) -> None:
        """Perform one immediate shared refresh only when cached data is stale or too short."""
        now_utc = dt_util.utcnow()
        now_local = dt_util.now(parse_zone(self.zone_id))
        self.refresh_adaptive_interval(now_local)
        needed_horizon = (
            self._watches.required_query_horizon(
                now_local, base_horizon_days=self.horizon_days
            )
            if self._watches is not None
            else self.horizon_days
        )
        have_horizon = min(
            (a.horizon_days for a in self.raw_data.values()), default=0
        )
        stale = (
            self.last_successful_update is None
            or (now_utc - self.last_successful_update) >= timedelta(seconds=60)
            or have_horizon < needed_horizon
        )
        if stale:
            await self.async_request_refresh()
        else:
            # Evaluate watches immediately against fresh cache with 0 HTTP requests!
            await self._async_evaluate_watches(
                self.raw_data, now_local=now_local, now_utc=now_utc
            )
            self.async_update_listeners()

    @property
    def _current_alert_signature(self) -> str:
        return (
            f"{self.studio_id}|{self.slot_filter.signature}|{self.alert_mode}|"
            f"{self.alert_max_days}"
        )

    @callback
    def async_cancel_cooldown_wakeup(self) -> None:
        """Cancel any scheduled post-cooldown refresh timer cleanly."""
        if self._unsub_cooldown_wakeup is not None:
            self._unsub_cooldown_wakeup()
            self._unsub_cooldown_wakeup = None

    @callback
    def _schedule_cooldown_wakeup(self, wake_at: datetime) -> None:
        self.async_cancel_cooldown_wakeup()
        self._unsub_cooldown_wakeup = async_track_point_in_time(
            self.hass, self._on_cooldown_expired, wake_at
        )

    @callback
    def _on_cooldown_expired(self, _now: datetime) -> None:
        self._unsub_cooldown_wakeup = None
        self.hass.async_create_task(self.async_request_refresh())

    async def async_load_state(self) -> None:
        """Restore persisted notified/pending slot keys, dates, filter signature, and cooldowns."""
        if self._store_loaded:
            return
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            self._initialized = bool(stored.get("initialized", False))
            # Backwards-compatible migration from 0.3.x 'active_keys' to 'notified_keys'
            raw_notified = stored.get("notified_keys")
            if raw_notified is None:
                raw_notified = stored.get("active_keys")
            if isinstance(raw_notified, list):
                self._notified_keys = {
                    str(k) for k in raw_notified[:MAX_PERSISTED_SLOT_KEYS]
                }
            raw_pending = stored.get("pending_keys")
            if isinstance(raw_pending, list):
                self._pending_keys = {
                    str(k) for k in raw_pending[:MAX_PERSISTED_SLOT_KEYS]
                }
            sig = stored.get("filter_signature")
            if isinstance(sig, str):
                self._stored_filter_signature = sig
            raw_dates = stored.get("known_dates")
            if isinstance(raw_dates, dict):
                self._known_dates = {
                    str(bid): {str(d) for d in vals}
                    for bid, vals in raw_dates.items()
                    if isinstance(vals, list)
                }
            raw_alerts = stored.get("last_alert_at")
            if isinstance(raw_alerts, dict):
                for bid, iso in raw_alerts.items():
                    if isinstance(iso, str):
                        try:
                            self._last_alert_at[str(bid)] = datetime.fromisoformat(iso)
                        except ValueError:
                            continue
        self._store_loaded = True

    async def async_remove_storage(self) -> None:
        """Remove persisted slot store when the config entry is deleted."""
        self.async_cancel_cooldown_wakeup()
        await self._store.async_remove()

    def _member_booked_windows(self) -> list[MemberBooking]:
        if self._bookings_coordinator is None:
            return []
        return [
            b
            for b in (self._bookings_coordinator.data or [])
            if b.booking_status != BookingStatus.CANCELED
        ]

    def _is_already_booked_by_member(
        self, slot: AppointmentSlot, bookings: list[MemberBooking]
    ) -> bool:
        for booking in bookings:
            if booking.start != slot.start or booking.end != slot.end:
                continue
            if booking.studio_id is not None and booking.studio_id != slot.studio_id:
                continue
            if booking.benefit_id is not None and booking.benefit_id != slot.benefit_id:
                continue
            return True
        return False

    def _next_member_booking_start(
        self, benefit_id: int | None, bookings: list[MemberBooking], now_local: datetime
    ) -> datetime | None:
        if benefit_id is not None:
            future_exact = [
                b.start
                for b in bookings
                if b.start > now_local and b.benefit_id == benefit_id
            ]
            if future_exact:
                return min(future_exact)
        future_appt = [
            b.start
            for b in bookings
            if b.start > now_local and b.item_type.upper() != "COURSE"
        ]
        return min(future_appt) if future_appt else None

    def _select_alert_candidates(
        self,
        raw_avail: BenefitAvailability,
        filtered_avail: BenefitAvailability,
        *,
        now_local: datetime,
        bookings: list[MemberBooking],
    ) -> list[AppointmentSlot]:
        pool = (
            raw_avail.slots
            if self.alert_mode == ALERT_MODE_ANY
            else filtered_avail.slots
        )
        eligible = [
            s
            for s in pool
            if s.start > now_local
            and not s.already_booked
            and not self._is_already_booked_by_member(s, bookings)
        ]

        if self.alert_mode == ALERT_MODE_NEXT_DAYS:
            cutoff_day = now_local.date() + timedelta(days=self.alert_max_days - 1)
            eligible = [s for s in eligible if s.start.date() <= cutoff_day]
        elif self.alert_mode == ALERT_MODE_BEFORE_NEXT_BOOKING:
            next_bk = self._next_member_booking_start(
                raw_avail.benefit_id, bookings, now_local
            )
            if next_bk is not None:
                eligible = [s for s in eligible if s.start < next_bk]

        return sorted(eligible, key=lambda s: (s.start, s.stable_key))

    @staticmethod
    def _classify_trigger_reason(
        new_slots: list[AppointmentSlot], prev_dates: set[str]
    ) -> str:
        if not prev_dates:
            return "new_slot"
        max_prev = max(prev_dates)
        new_dates = {s.start.date().isoformat() for s in new_slots}
        if any(d > max_prev for d in new_dates):
            return "new_days_published"
        return "released_slot"

    async def _fetch(self) -> dict[int, BenefitAvailability]:
        await self.async_load_state()
        recovering_from_error = self.last_error_code is not None
        benefit_ids = list(self.benefit_ids)
        if not benefit_ids:
            discovered = await self.client.async_get_benefits(self.studio_id)
            benefit_ids = [b.benefit_id for b in discovered]
            self._benefit_names = {b.benefit_id: b.name for b in discovered}

        studio_detail = (
            self._club_coordinator.data.detail if self._club_coordinator.data else None
        )
        zone_id = studio_detail.zone_id if studio_detail else self.zone_id
        now_local = dt_util.now(parse_zone(zone_id))
        now_utc = dt_util.utcnow()
        bookings = self._member_booked_windows()

        current_sig = self._current_alert_signature
        filter_changed = (
            self._initialized
            and self._stored_filter_signature is not None
            and self._stored_filter_signature != current_sig
        )

        results: dict[int, BenefitAvailability] = {}
        raw_results: dict[int, BenefitAvailability] = {}
        all_eligible_keys: set[str] = set()
        prev_notified = set(self._notified_keys)
        prev_pending = set(self._pending_keys)
        next_notified: set[str] = set()
        next_pending: set[str] = set()
        new_known_dates: dict[str, set[str]] = {}
        new_events: list[dict[str, Any]] = []
        earliest_wakeup: datetime | None = None

        effective_horizon = (
            self._watches.required_query_horizon(
                now_local, base_horizon_days=self.horizon_days
            )
            if self._watches is not None
            else self.horizon_days
        )

        for benefit_id in benefit_ids:
            raw_avail = await self.client.async_get_benefit_availability(
                self.studio_id,
                benefit_id,
                horizon_days=effective_horizon,
                studio_detail=studio_detail,
                benefit_name=self._benefit_names.get(benefit_id),
            )
            self._benefit_names[benefit_id] = raw_avail.benefit_name
            raw_results[benefit_id] = raw_avail
            avail = _apply_slot_filter(raw_avail, self.slot_filter, zone_id=zone_id)
            results[benefit_id] = avail

            bid_key = str(benefit_id)
            prev_dates = self._known_dates.get(bid_key, set())
            new_known_dates[bid_key] = {
                s.start.date().isoformat() for s in raw_avail.slots
            }

            candidates = self._select_alert_candidates(
                raw_avail, avail, now_local=now_local, bookings=bookings
            )
            cand_keys = {s.stable_key for s in candidates}
            all_eligible_keys |= cand_keys

            if (not self._initialized) or filter_changed:
                # Re-baseline cleanly on initial setup or filter change without firing spam
                next_notified |= cand_keys
                continue

            if recovering_from_error:
                # Preserve still-available cooldown-held pending slots across brief outages,
                # while re-baselining non-pending slots silently so outage recovery never floods
                still_pending = cand_keys & prev_pending
                next_pending |= still_pending
                next_notified |= cand_keys - still_pending
                continue

            # Keep previously notified keys that are STILL available (vanished keys drop naturally)
            still_notified = cand_keys & prev_notified
            next_notified |= still_notified

            # Any currently available eligible slot NOT already notified becomes (or stays) pending!
            pending_slots = [s for s in candidates if s.stable_key not in still_notified]
            if not pending_slots:
                continue

            # Check per-benefit cooldown
            cooldown_active = False
            if self.alert_cooldown_minutes > 0:
                last_at = self._last_alert_at.get(bid_key)
                cooldown_delta = timedelta(minutes=self.alert_cooldown_minutes)
                if last_at is not None and (now_utc - last_at) < cooldown_delta:
                    cooldown_active = True
                    wake_at = last_at + cooldown_delta + timedelta(seconds=1)
                    if earliest_wakeup is None or wake_at < earliest_wakeup:
                        earliest_wakeup = wake_at

            if cooldown_active:
                # Hold in pending_keys (NEVER mark notified!) so they are delivered after cooldown
                next_pending |= {s.stable_key for s in pending_slots}
                continue

            # Cooldown expired (or 0): deliver pending slots now (re-filtered & sorted!)
            delayed = any(s.stable_key in prev_pending for s in pending_slots)
            deliver_slots = (
                [pending_slots[0]]
                if self.alert_mode == ALERT_MODE_BEST_ONLY
                else pending_slots
            )
            trigger_reason = self._classify_trigger_reason(deliver_slots, prev_dates)
            self._last_alert_at[bid_key] = now_utc

            if self.alert_group_slots:
                next_notified |= {s.stable_key for s in pending_slots}
                first = deliver_slots[0]
                new_events.append(
                    {
                        "entry_id": (
                            self.config_entry.entry_id if self.config_entry else None
                        ),
                        "club_name": self.studio_name,
                        "benefit_id": avail.benefit_id,
                        "service_name": avail.benefit_name,
                        "slot_key": first.stable_key,
                        "start": first.start.isoformat(),
                        "end": first.end.isoformat(),
                        "booking_url": avail.booking_url,
                        "slots_count": len(deliver_slots),
                        "grouped": len(deliver_slots) > 1,
                        "delayed_by_cooldown": delayed,
                        "trigger_reason": trigger_reason,
                        "alert_mode": self.alert_mode,
                        "slots": [
                            {
                                "slot_key": s.stable_key,
                                "start": s.start.isoformat(),
                                "end": s.end.isoformat(),
                            }
                            for s in deliver_slots[:10]
                        ],
                    }
                )
            else:
                emitted = deliver_slots[:_MAX_UNGROUPED_EVENTS_PER_POLL]
                overflow = deliver_slots[_MAX_UNGROUPED_EVENTS_PER_POLL:]
                next_notified |= {s.stable_key for s in emitted}
                if self.alert_mode == ALERT_MODE_BEST_ONLY:
                    next_notified |= {s.stable_key for s in pending_slots}
                else:
                    next_pending |= {s.stable_key for s in overflow}
                new_events.extend(
                    {
                        "entry_id": (
                            self.config_entry.entry_id
                            if self.config_entry
                            else None
                        ),
                        "club_name": self.studio_name,
                        "benefit_id": avail.benefit_id,
                        "service_name": avail.benefit_name,
                        "slot_key": slot.stable_key,
                        "start": slot.start.isoformat(),
                        "end": slot.end.isoformat(),
                        "booking_url": avail.booking_url,
                        "slots_count": 1,
                        "grouped": False,
                        "delayed_by_cooldown": delayed,
                        "trigger_reason": trigger_reason,
                        "alert_mode": self.alert_mode,
                    }
                    for slot in emitted
                )

        # Schedule or clear post-cooldown wakeup cleanly
        if earliest_wakeup is not None:
            self._schedule_cooldown_wakeup(earliest_wakeup)
        else:
            self.async_cancel_cooldown_wakeup()

        # Keep full in-memory sets for active horizon; bound persisted snapshots cleanly
        bounded_notified = sorted(next_notified)[-MAX_PERSISTED_SLOT_KEYS:]
        bounded_pending = sorted(next_pending)[-MAX_PERSISTED_SLOT_KEYS:]

        changed = (
            (not self._initialized)
            or (next_notified != self._notified_keys)
            or (next_pending != self._pending_keys)
            or (self._stored_filter_signature != current_sig)
            or (new_known_dates != self._known_dates)
            or bool(new_events)
        )
        self._notified_keys = next_notified
        self._pending_keys = next_pending
        self._stored_filter_signature = current_sig
        self._known_dates = new_known_dates
        self._initialized = True
        self.raw_data = raw_results

        if changed:
            await self._store.async_save(
                {
                    "initialized": True,
                    "notified_keys": bounded_notified,
                    "pending_keys": bounded_pending,
                    "filter_signature": self._stored_filter_signature,
                    "known_dates": {
                        k: sorted(v)[-35:] for k, v in self._known_dates.items()
                    },
                    "last_alert_at": {
                        k: v.isoformat() for k, v in self._last_alert_at.items()
                    },
                }
            )

        if self.enable_alerts:
            for payload in new_events:
                self.hass.bus.async_fire(EVENT_SLOT_AVAILABLE, payload)

        # Evaluate active autonomous watches against shared raw availability (zero LLM)
        if self._watches is not None and not recovering_from_error:
            await self._async_evaluate_watches(
                raw_results, now_local=now_local, now_utc=now_utc
            )

        return results

    async def _async_evaluate_watches(
        self,
        raw_results: dict[int, BenefitAvailability],
        *,
        now_local: datetime,
        now_utc: datetime,
    ) -> None:
        if self._watches is None:
            return
        bookings = self._member_booked_windows()
        next_bk_any = self._next_member_booking_start(None, bookings, now_local)
        poll_mins = self.refresh_adaptive_interval(now_local)
        next_check = now_utc + timedelta(minutes=poll_mins)
        opts = self.config_entry.options if self.config_entry else {}
        allow_writes = bool(
            self.client.is_member_mode
            and opts.get(CONF_ALLOW_BOOKING_WRITES, False)
        )
        allow_auto = bool(
            allow_writes and opts.get(CONF_ALLOW_AUTO_BOOKING, False)
        )
        allow_cont = bool(
            allow_writes and opts.get(CONF_ALLOW_CONTINGENT_BOOKING, False)
        )
        reconcile_cb = (
            (lambda: self.client.async_get_bookings_detailed(zone_id=self.zone_id))
            if self.client.is_member_mode
            else None
        )
        watch_events = await self._watches.async_evaluate(
            raw_results,
            now_local=now_local,
            now_utc=now_utc,
            club_name=self.studio_name,
            entry_id=self.config_entry.entry_id if self.config_entry else None,
            next_booking_start=next_bk_any,
            next_check_at=next_check,
            allow_booking_writes=allow_writes,
            allow_auto_booking=allow_auto,
            allow_contingent_booking=allow_cont,
            auto_book_callback=self._auto_book_callback,
            reconcile_bookings=reconcile_cb,
        )
        # Recompute adaptive interval after evaluation (e.g. if a watch just booked/expired)
        self.refresh_adaptive_interval(now_local)
        if self.enable_alerts:
            for ev in watch_events:
                if "event_type" in ev and "payload" in ev:
                    self.hass.bus.async_fire(ev["event_type"], ev["payload"])
                else:
                    self.hass.bus.async_fire(EVENT_WATCH_MATCHED, ev)


class CoursesCoordinator(_BasePFCoordinator[list[CourseSession]]):
    """Coordinator for scheduled club classes/courses."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
    ) -> None:
        interval = int(
            entry.options.get(CONF_COURSES_SCAN_INTERVAL, DEFAULT_COURSES_SCAN_INTERVAL)
        )
        super().__init__(hass, entry, client, "courses", interval)
        self.studio_id = int(entry.data[CONF_STUDIO_ID])
        self.zone_id = str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE))

    async def _fetch(self) -> list[CourseSession]:
        return await self.client.async_get_courses(
            self.studio_id, days=14, zone_id=self.zone_id
        )


class BookingsCoordinator(_BasePFCoordinator[list[MemberBooking]]):
    """Coordinator for authenticated member's upcoming bookings (Mis reservas)."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
    ) -> None:
        interval = int(
            entry.options.get(
                CONF_BOOKINGS_SCAN_INTERVAL, DEFAULT_BOOKINGS_SCAN_INTERVAL
            )
        )
        super().__init__(hass, entry, client, "bookings", interval)
        self.zone_id = str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE))

    async def _fetch(self) -> list[MemberBooking]:
        return await self.client.async_get_bookings(zone_id=self.zone_id)


class AttendanceCoordinator(_BasePFCoordinator[AttendanceSummary]):
    """Coordinator for optional member attendance statistics."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PlanetFitnessConfigEntry,
        client: PlanetFitnessClient,
    ) -> None:
        super().__init__(
            hass, entry, client, "attendance", DEFAULT_ATTENDANCE_SCAN_INTERVAL
        )
        self.zone_id = str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE))

    async def _fetch(self) -> AttendanceSummary:
        return await self.client.async_get_attendance_summary(zone_id=self.zone_id)


@dataclass
class PlanetFitnessRuntimeData:
    """Typed runtime container stored on ConfigEntry.runtime_data."""

    client: PlanetFitnessClient
    club: ClubCoordinator
    cuts: CutsCoordinator
    courses: CoursesCoordinator
    bookings: BookingsCoordinator | None
    attendance: AttendanceCoordinator | None
    watches: WatchManager
    confirmations: ConfirmationStore
    studio_id: int
    studio_name: str
    is_member_mode: bool

    @property
    def allow_booking_writes(self) -> bool:
        return bool(
            self.is_member_mode
            and self.club.config_entry is not None
            and self.club.config_entry.options.get(CONF_ALLOW_BOOKING_WRITES, False)
        )

    @property
    def allow_auto_booking(self) -> bool:
        return bool(
            self.allow_booking_writes
            and self.club.config_entry is not None
            and self.club.config_entry.options.get(CONF_ALLOW_AUTO_BOOKING, False)
        )

    @property
    def allow_contingent_booking(self) -> bool:
        return bool(
            self.allow_booking_writes
            and self.club.config_entry is not None
            and self.club.config_entry.options.get(CONF_ALLOW_CONTINGENT_BOOKING, False)
        )


def _apply_slot_filter(
    avail: BenefitAvailability,
    slot_filter: SlotFilter,
    *,
    zone_id: str | None = None,
) -> BenefitAvailability:
    """Filter PF Cuts slots by weekday and local time window without losing raw count."""
    total_raw = len(avail.slots)
    if not slot_filter.is_active:
        return replace(
            avail,
            total_unfiltered_slots=total_raw,
            active_filter=slot_filter.as_dict(),
        )
    filtered = tuple(
        s for s in avail.slots if slot_filter.matches(s, zone_id=zone_id)
    )
    status = avail.status
    if filtered:
        status = SlotAvailabilityStatus.AVAILABLE
    elif status == SlotAvailabilityStatus.AVAILABLE:
        status = SlotAvailabilityStatus.NO_SLOTS
    return replace(
        avail,
        status=status,
        slots=filtered,
        next_available_slot=filtered[0] if filtered else None,
        total_unfiltered_slots=total_raw,
        active_filter=slot_filter.as_dict(),
    )


def is_member_entry(entry: ConfigEntry) -> bool:
    return entry.data.get(CONF_AUTH_MODE) == AUTH_MODE_MEMBER


def is_attendance_enabled(entry: ConfigEntry) -> bool:
    return is_member_entry(entry) and bool(
        entry.options.get(CONF_ENABLE_ATTENDANCE, False)
    )
