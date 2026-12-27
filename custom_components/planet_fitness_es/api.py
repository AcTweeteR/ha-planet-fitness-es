"""Isolated async HTTP client for Planet Fitness España (miembro.planetfitness.es).

Protocol conventions for MySports/Magicline session login, active check-ins, and
courses endpoints draw from homeassistant-MySports (MIT License, Copyright 2026 Jonas),
rewritten completely for async aiohttp against Spain's official white-label portal
https://miembro.planetfitness.es with dynamic tenant discovery, TLS verification,
strict concurrency limiting, Retry-After handling, and zero retries on write operations.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import aiohttp

from .const import (
    BACKOFF_BASE_SECONDS,
    BACKOFF_MAX_SECONDS,
    CLIENT_TYPE_HEADER,
    DEFAULT_LANGUAGE,
    DEFAULT_TENANT,
    DEFAULT_TIMEZONE,
    MAX_CONCURRENT_REQUESTS,
    MAX_READ_RETRIES,
    PORTAL_ALLOWED_HOST,
    PORTAL_BASE_URL,
    PORTAL_USER_AGENT,
    PROVIDER_MAX_RANGE_DAYS,
    REQUEST_TIMEOUT_SECONDS,
    SESSION_TTL_HOURS,
)
from .hours import build_club_hours
from .models import (
    AppointmentSlot,
    AttendanceSummary,
    BenefitAvailability,
    BenefitSummary,
    CancellationRule,
    ClosingPeriod,
    ClubOccupancy,
    CourseSession,
    MemberBooking,
    OccupancyLevel,
    OpeningHourEntry,
    SlotAvailabilityStatus,
    StudioDetail,
    StudioSummary,
    UtilizationHour,
    WhitelabelConfig,
    build_portal_url,
    opaque_hash,
    parse_magicline_date,
    parse_magicline_datetime,
    parse_zone,
)

_LOGGER = logging.getLogger(__name__)


class PlanetFitnessError(Exception):
    """Base error for Planet Fitness España API failures."""


class PlanetFitnessAuthError(PlanetFitnessError):
    """Raised on HTTP 401 or invalid member credentials."""


class PlanetFitnessPermissionError(PlanetFitnessError):
    """Raised on HTTP 403 when the member lacks permission for a resource."""


class PlanetFitnessRateLimitError(PlanetFitnessError):
    """Raised on HTTP 429 rate limiting."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PlanetFitnessTransientError(PlanetFitnessError):
    """Raised on temporary network, timeout, or 5xx errors."""


class PlanetFitnessUnexpectedResponseError(PlanetFitnessError):
    """Raised when the provider returns malformed or unexpected JSON."""


class PlanetFitnessBookingError(PlanetFitnessError):
    """Raised when a booking or cancellation cannot be completed or verified."""


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return None
    return max(0.0, min(seconds, 300.0))


def _ensure_official_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != PORTAL_ALLOWED_HOST:
        raise PlanetFitnessError("Refusing request to non-official host")


class PlanetFitnessClient:
    """Async API client strictly scoped to https://miembro.planetfitness.es."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str | None = None,
        password: str | None = None,
        base_url: str = PORTAL_BASE_URL,
    ) -> None:
        _ensure_official_url(base_url)
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._email = email.strip() if email else None
        self._password = password
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        self._auth_lock = asyncio.Lock()
        self._whitelabel: WhitelabelConfig | None = None
        self._authenticated_until: datetime | None = None
        self._bearer_token: str | None = None
        self._cookies: dict[str, str] = {}
        self.request_count: int = 0

    @property
    def is_member_mode(self) -> bool:
        return bool(self._email and self._password)

    def _base_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Accept-Language": DEFAULT_LANGUAGE,
            "User-Agent": PORTAL_USER_AGENT,
            "X-Nox-Client-Type": CLIENT_TYPE_HEADER,
            "X-Nox-Web-Context": "",
        }
        tenant = self._whitelabel.tenant_name if self._whitelabel else DEFAULT_TENANT
        headers["X-Tenant"] = tenant
        if self._whitelabel and self._whitelabel.public_facility_group:
            headers["X-Public-Facility-Group"] = (
                self._whitelabel.public_facility_group
            )
        if self._bearer_token:
            headers["Authorization"] = f"bearer {self._bearer_token}"
        return headers

    async def async_discover_whitelabel(self) -> WhitelabelConfig:
        """Discover tenantName and publicFacilityGroup from /whitelabelconfigs/web."""
        if self._whitelabel is not None:
            return self._whitelabel
        data = await self._request_json(
            "GET",
            "/whitelabelconfigs/web",
            require_auth=False,
            include_tenant_headers=False,
        )
        if not isinstance(data, dict) or not data.get("tenantName"):
            raise PlanetFitnessUnexpectedResponseError(
                "Whitelabel config did not return a valid tenantName"
            )
        self._whitelabel = WhitelabelConfig(
            tenant_name=str(data["tenantName"]),
            public_facility_group=(
                str(data["publicFacilityGroup"])
                if data.get("publicFacilityGroup")
                else None
            ),
            platform_name=str(data.get("platformName") or "Planet Fitness España"),
        )
        return self._whitelabel

    async def async_login(self, force: bool = False) -> None:
        """Authenticate against https://miembro.planetfitness.es/login."""
        if not self.is_member_mode:
            raise PlanetFitnessAuthError("Member credentials are not configured")

        async with self._auth_lock:
            now = datetime.now(UTC)
            if (
                not force
                and self._authenticated_until is not None
                and now < self._authenticated_until
            ):
                return

            await self.async_discover_whitelabel()
            raw_creds = f"{self._email}:{self._password}".encode()
            basic = base64.b64encode(raw_creds).decode("ascii")
            headers = self._base_headers()
            headers["Content-Type"] = "application/json"
            headers["Authorization"] = f"Basic {basic}"

            url = f"{self._base_url}/login"
            _ensure_official_url(url)
            payload = {"username": self._email, "password": self._password}

            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
            try:
                async with self._semaphore:
                    self.request_count += 1
                    async with self._session.post(
                        url, json=payload, headers=headers, timeout=timeout
                    ) as resp:
                        if resp.status == 401:
                            self._authenticated_until = None
                            raise PlanetFitnessAuthError("Invalid Planet Fitness credentials")
                        if resp.status == 403:
                            self._authenticated_until = None
                            raise PlanetFitnessPermissionError(
                                "Account login forbidden by provider"
                            )
                        if resp.status == 429:
                            raise PlanetFitnessRateLimitError(
                                "Rate limited during login",
                                retry_after=_parse_retry_after(
                                    resp.headers.get("Retry-After")
                                ),
                            )
                        if resp.status >= 500:
                            raise PlanetFitnessTransientError(
                                f"Login server error HTTP {resp.status}"
                            )
                        if resp.status not in (200, 204):
                            raise PlanetFitnessTransientError(
                                f"Unexpected login status HTTP {resp.status}"
                            )
                        # Capture session cookies returned by the portal
                        for name, morsel in resp.cookies.items():
                            self._cookies[name] = morsel.value
                        # Some deployments also return a bearer token header/body
                        auth_hdr = resp.headers.get("Authorization", "")
                        if auth_hdr.lower().startswith("bearer "):
                            self._bearer_token = auth_hdr.split(" ", 1)[1].strip()
                        elif resp.content_length and resp.content_length > 0:
                            try:
                                body = await resp.json(content_type=None)
                                if isinstance(body, dict) and isinstance(
                                    body.get("token"), str
                                ):
                                    self._bearer_token = body["token"]
                            except (ValueError, aiohttp.ContentTypeError):
                                _LOGGER.debug("Login response had no JSON token body")
            except (TimeoutError, aiohttp.ClientError) as err:
                raise PlanetFitnessTransientError(
                    f"Connection error during login: {err.__class__.__name__}"
                ) from err

            self._authenticated_until = now + timedelta(hours=SESSION_TTL_HOURS)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        require_auth: bool = False,
        include_tenant_headers: bool = True,
        allow_retry: bool = True,
        allow_404: bool = False,
    ) -> Any:
        """Execute an HTTP request with TLS, concurrency control, and safe retries."""
        if include_tenant_headers and self._whitelabel is None:
            await self.async_discover_whitelabel()

        if require_auth:
            await self.async_login()

        url = f"{self._base_url}{path}"
        _ensure_official_url(url)

        is_write = method.upper() not in ("GET", "HEAD")
        max_attempts = 1 if (is_write or not allow_retry) else MAX_READ_RETRIES
        reauth_attempted = False

        for attempt in range(max_attempts):
            headers = (
                self._base_headers()
                if include_tenant_headers
                else {
                    "Accept": "application/json",
                    "User-Agent": PORTAL_USER_AGENT,
                    "X-Nox-Client-Type": CLIENT_TYPE_HEADER,
                }
            )
            if json_body is not None:
                headers["Content-Type"] = "application/json"

            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
            try:
                async with self._semaphore:
                    self.request_count += 1
                    async with self._session.request(
                        method,
                        url,
                        params=params,
                        json=json_body,
                        headers=headers,
                        cookies=self._cookies or None,
                        timeout=timeout,
                    ) as resp:
                        for name, morsel in resp.cookies.items():
                            self._cookies[name] = morsel.value

                        if resp.status == 401:
                            if require_auth and not reauth_attempted and not is_write:
                                reauth_attempted = True
                                self._authenticated_until = None
                                await self.async_login(force=True)
                                continue
                            raise PlanetFitnessAuthError("Authentication expired or invalid")

                        if resp.status == 403:
                            raise PlanetFitnessPermissionError(
                                f"Access forbidden for {path}"
                            )

                        if resp.status == 404 and allow_404:
                            return None

                        if resp.status == 429:
                            retry_after = _parse_retry_after(
                                resp.headers.get("Retry-After")
                            )
                            if attempt < max_attempts - 1 and (
                                retry_after is None or retry_after <= 15.0
                            ):
                                wait = (
                                    retry_after
                                    if retry_after is not None
                                    else self._backoff_delay(attempt)
                                )
                                await asyncio.sleep(wait)
                                continue
                            raise PlanetFitnessRateLimitError(
                                f"Rate limited on {path}", retry_after=retry_after
                            )

                        if resp.status >= 500:
                            if attempt < max_attempts - 1:
                                await asyncio.sleep(self._backoff_delay(attempt))
                                continue
                            raise PlanetFitnessTransientError(
                                f"Provider returned HTTP {resp.status} on {path}"
                            )

                        if resp.status == 204:
                            return None

                        if resp.status >= 400:
                            raise PlanetFitnessError(
                                f"Request {method} {path} failed with HTTP {resp.status}"
                            )

                        text = await resp.text()
                        if not text.strip():
                            return None
                        try:
                            return await resp.json(content_type=None)
                        except Exception as err:
                            raise PlanetFitnessUnexpectedResponseError(
                                f"Malformed JSON from {path}"
                            ) from err

            except (TimeoutError, aiohttp.ClientError) as err:
                if attempt < max_attempts - 1:
                    await asyncio.sleep(self._backoff_delay(attempt))
                    continue
                raise PlanetFitnessTransientError(
                    f"Network error on {path}: {err.__class__.__name__}"
                ) from err

        raise PlanetFitnessTransientError(f"Exhausted retries on {path}")

    @staticmethod
    def _backoff_delay(attempt: int) -> float:
        base = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2**attempt))
        return base + random.uniform(0.0, 0.5 * base)

    # ------------------------------------------------------------------
    # Discovery & member verification
    # ------------------------------------------------------------------

    async def async_get_studios(self) -> list[StudioSummary]:
        """List all Planet Fitness España clubs."""
        data = await self._request_json("GET", "/nox/public/v1/studios")
        if not isinstance(data, list):
            raise PlanetFitnessUnexpectedResponseError("Studios payload is not a list")
        studios: list[StudioSummary] = []
        for item in data:
            if not isinstance(item, dict) or "id" not in item or "name" not in item:
                continue
            addr = item.get("address") or {}
            studios.append(
                StudioSummary(
                    studio_id=int(item["id"]),
                    name=str(item["name"]).strip(),
                    zone_id=str(item.get("zoneId") or DEFAULT_TIMEZONE),
                    city=str(addr.get("city")).strip() if addr.get("city") else None,
                    country_code=str(addr.get("countryCode") or "ES"),
                )
            )
        return sorted(studios, key=lambda s: s.name.lower())

    async def async_get_studio_detail(self, studio_id: int) -> StudioDetail:
        """Fetch studio details including opening hours and closing dates."""
        data = await self._request_json("GET", f"/nox/public/v1/studios/{studio_id}")
        if not isinstance(data, dict) or "id" not in data:
            raise PlanetFitnessUnexpectedResponseError("Invalid studio detail payload")

        opening: list[OpeningHourEntry] = []
        for row in data.get("openingHours") or []:
            if not isinstance(row, dict):
                continue
            day_from = row.get("dayOfWeekFrom")
            day_to = row.get("dayOfWeekTo") or day_from
            time_from = row.get("timeFrom")
            time_to = row.get("timeTo")
            if day_from and time_from and time_to:
                opening.append(
                    OpeningHourEntry(
                        day_from=str(day_from),
                        day_to=str(day_to),
                        time_from=str(time_from),
                        time_to=str(time_to),
                    )
                )

        closing: list[ClosingPeriod] = []
        for row in data.get("closingHoursDtos") or []:
            if not isinstance(row, dict):
                continue
            start_d = parse_magicline_date(row.get("from"))
            end_d = parse_magicline_date(row.get("until")) or start_d
            if start_d and end_d:
                closing.append(ClosingPeriod(start_date=start_d, end_date=end_d))

        return StudioDetail(
            studio_id=int(data["id"]),
            name=str(data.get("name") or f"Club {studio_id}").strip(),
            zone_id=str(data.get("zoneId") or DEFAULT_TIMEZONE),
            opening_hours=tuple(opening),
            closing_periods=tuple(closing),
        )

    async def async_verify_member_account(self) -> tuple[str, int | None]:
        """Verify member credentials and return (opaque_account_hash, home_studio_id).

        Personal identifiers (name, email, member number) are never returned or stored.
        """
        await self.async_login(force=True)
        info = await self._request_json("GET", "/v1/me/info", require_auth=True)
        home_studio_id: int | None = None
        raw_identity = (self._email or "").lower()

        if isinstance(info, dict):
            if info.get("id") is not None:
                raw_identity = f"uid:{info['id']}"
            elif info.get("uuid"):
                raw_identity = f"uuid:{info['uuid']}"
            connects = info.get("studioConnects")
            if isinstance(connects, list):
                primary = next(
                    (c for c in connects if isinstance(c, dict) and c.get("primary")),
                    connects[0] if connects and isinstance(connects[0], dict) else None,
                )
                if primary and primary.get("studioId") is not None:
                    home_studio_id = int(primary["studioId"])

        if home_studio_id is None:
            home = await self._request_json(
                "GET", "/nox/v1/studios/home", require_auth=True, allow_404=True
            )
            if isinstance(home, dict) and home.get("id") is not None:
                home_studio_id = int(home["id"])

        tenant = self._whitelabel.tenant_name if self._whitelabel else DEFAULT_TENANT
        return opaque_hash(f"{tenant}:{raw_identity}"), home_studio_id

    # ------------------------------------------------------------------
    # PF Cuts / single-appointment benefits
    # ------------------------------------------------------------------

    async def async_get_benefits(self, studio_id: int) -> list[BenefitSummary]:
        """Discover bookable single-appointment services (e.g. PF Cuts) for a club."""
        prefix = "/nox/v1" if self.is_member_mode else "/nox/public/v1"
        data = await self._request_json(
            "GET",
            f"{prefix}/bookableitems/benefits",
            params={"organizationUnitIds": str(studio_id)},
            require_auth=self.is_member_mode,
        )
        if not isinstance(data, list):
            raise PlanetFitnessUnexpectedResponseError("Benefits payload is not a list")
        result: list[BenefitSummary] = []
        for item in data:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            booking_info = item.get("bookingInfo")
            usable = (
                booking_info.get("usable")
                if isinstance(booking_info, dict)
                and isinstance(booking_info.get("usable"), bool)
                else None
            )
            result.append(
                BenefitSummary(
                    benefit_id=int(item["id"]),
                    name=str(item.get("name") or f"Servicio {item['id']}").strip(),
                    duration_minutes=(
                        int(item["duration"])
                        if isinstance(item.get("duration"), int)
                        else None
                    ),
                    category_key=(
                        str(item["categoryKey"]) if item.get("categoryKey") else None
                    ),
                    usable=usable,
                )
            )
        return sorted(result, key=lambda b: b.name.lower())

    async def async_get_benefit_availability(
        self,
        studio_id: int,
        benefit_id: int,
        *,
        horizon_days: int = 14,
        studio_detail: StudioDetail | None = None,
        benefit_name: str | None = None,
        start_day: date | None = None,
    ) -> BenefitAvailability:
        """Query PF Cuts / appointment availability chunked to <=7-day provider windows."""
        zone_id = studio_detail.zone_id if studio_detail else DEFAULT_TIMEZONE
        tz = parse_zone(zone_id)
        now = datetime.now(tz)
        first_day = start_day or now.date()
        last_day = first_day + timedelta(days=max(1, horizon_days) - 1)

        prefix = "/nox/v4" if self.is_member_mode else "/nox/public/v4"
        path = f"{prefix}/bookable-items/single-appointment-benefit/{benefit_id}"

        collected_slots: dict[str, AppointmentSlot] = {}
        resolved_name = benefit_name or f"Servicio {benefit_id}"
        duration_minutes: int | None = None
        usable: bool | None = None
        cost_amount: float | None = None
        cost_currency: str | None = None
        upcoming_dt: datetime | None = None

        cursor = first_day
        while cursor <= last_day:
            chunk_end = min(
                last_day, cursor + timedelta(days=PROVIDER_MAX_RANGE_DAYS - 1)
            )
            payload = await self._request_json(
                "GET",
                path,
                params={
                    "organizationUnitIds": str(studio_id),
                    "startDate": cursor.isoformat(),
                    "endDate": chunk_end.isoformat(),
                },
                require_auth=self.is_member_mode,
            )
            if not isinstance(payload, dict):
                raise PlanetFitnessUnexpectedResponseError(
                    "Single-appointment availability response is not a dict"
                )
            if payload.get("name"):
                resolved_name = str(payload["name"]).strip()
            if isinstance(payload.get("duration"), int):
                duration_minutes = payload["duration"]
            booking_info = payload.get("bookingInfo")
            if isinstance(booking_info, dict):
                if isinstance(booking_info.get("usable"), bool):
                    usable = booking_info["usable"]
                money = booking_info.get("money")
                if isinstance(money, dict) and money.get("amount") is not None:
                    try:
                        cost_amount = float(money["amount"])
                    except (TypeError, ValueError):
                        pass
                    if money.get("currency"):
                        cost_currency = str(money["currency"])
            if payload.get("upcomingAppointmentDateTime"):
                parsed_up = parse_magicline_datetime(
                    payload["upcomingAppointmentDateTime"], zone_id
                )
                if parsed_up and (upcoming_dt is None or parsed_up < upcoming_dt):
                    upcoming_dt = parsed_up

            for slot in self._parse_slots(
                payload.get("slots"), studio_id, benefit_id, zone_id
            ):
                if slot.bookable and not slot.already_booked and slot.end > now:
                    collected_slots[slot.stable_key] = slot

            cursor = chunk_end + timedelta(days=1)

        ordered_slots = tuple(
            sorted(collected_slots.values(), key=lambda s: (s.start, s.stable_key))
        )
        next_slot: AppointmentSlot | None = ordered_slots[0] if ordered_slots else None
        next_available_exists = bool(ordered_slots or upcoming_dt)

        if not ordered_slots:
            next_payload = await self._request_json(
                "GET",
                f"{path}/next-available",
                params={
                    "organizationUnitIds": str(studio_id),
                    "startDate": first_day.isoformat(),
                },
                require_auth=self.is_member_mode,
                allow_404=True,
            )
            if isinstance(next_payload, dict):
                item = next_payload.get("bookableItem")
                if isinstance(item, dict):
                    next_available_exists = True
                    extra_slots = self._parse_slots(
                        item.get("slots"), studio_id, benefit_id, zone_id
                    )
                    valid_extra = [
                        s
                        for s in extra_slots
                        if s.bookable and not s.already_booked and s.end > now
                    ]
                    if valid_extra:
                        next_slot = min(valid_extra, key=lambda s: s.start)

        status = self._classify_availability(
            slots=ordered_slots,
            usable=usable,
            next_available_exists=next_available_exists,
            studio_detail=studio_detail,
            first_day=first_day,
            last_day=last_day,
        )

        return BenefitAvailability(
            studio_id=studio_id,
            benefit_id=benefit_id,
            benefit_name=resolved_name,
            duration_minutes=duration_minutes,
            status=status,
            slots=ordered_slots,
            next_available_slot=next_slot,
            horizon_days=horizon_days,
            booking_url=build_portal_url(f"/appointment/{benefit_id}"),
            usable=usable,
            cost_amount=cost_amount,
            cost_currency=cost_currency,
            checked_at=datetime.now(UTC),
        )

    @staticmethod
    def _parse_slots(
        raw_slots: Any, studio_id: int, benefit_id: int, zone_id: str
    ) -> list[AppointmentSlot]:
        if not isinstance(raw_slots, list):
            return []
        slots: list[AppointmentSlot] = []
        for entry in raw_slots:
            if not isinstance(entry, dict):
                continue
            raw_start = entry.get("startDateTime")
            raw_end = entry.get("endDateTime")
            start = parse_magicline_datetime(raw_start, zone_id)
            end = parse_magicline_datetime(raw_end, zone_id)
            if not start or not end or not isinstance(raw_start, str) or not isinstance(raw_end, str):
                continue

            slot_studio_id = studio_id
            studio_obj = entry.get("studio")
            if isinstance(studio_obj, dict) and studio_obj.get("id") is not None:
                slot_studio_id = int(studio_obj["id"])

            resource_ids: list[int] = []
            labels: list[str] = []
            for loc in entry.get("locations") or []:
                if isinstance(loc, dict) and loc.get("id") is not None:
                    resource_ids.append(int(loc["id"]))
            for emp in entry.get("employees") or []:
                if isinstance(emp, dict):
                    if emp.get("id") is not None:
                        resource_ids.append(int(emp["id"]))
                    # Use only non-sensitive displayed first name / role if present
                    disp = emp.get("displayedName")
                    if isinstance(disp, str) and disp.strip():
                        labels.append(disp.strip())

            slots.append(
                AppointmentSlot(
                    studio_id=slot_studio_id,
                    benefit_id=benefit_id,
                    start=start,
                    end=end,
                    raw_start=raw_start,
                    raw_end=raw_end,
                    resource_ids=tuple(resource_ids),
                    resource_label=", ".join(labels) if labels else None,
                    bookable=bool(entry.get("bookable", True)),
                    already_booked=bool(entry.get("alreadyBooked", False)),
                    on_waiting_list=bool(entry.get("onWaitingList", False)),
                )
            )
        return slots

    @staticmethod
    def _classify_availability(
        *,
        slots: tuple[AppointmentSlot, ...],
        usable: bool | None,
        next_available_exists: bool,
        studio_detail: StudioDetail | None,
        first_day: date,
        last_day: date,
    ) -> SlotAvailabilityStatus:
        if usable is False:
            return SlotAvailabilityStatus.SERVICE_NOT_INCLUDED
        if slots:
            return SlotAvailabilityStatus.AVAILABLE
        if studio_detail is not None:
            hours = build_club_hours(
                studio_detail.opening_hours, studio_detail.closing_periods
            )
            if hours.is_closed_range(first_day, last_day):
                return SlotAvailabilityStatus.CLUB_CLOSED
        if not next_available_exists:
            return SlotAvailabilityStatus.AGENDA_NOT_PUBLISHED
        return SlotAvailabilityStatus.NO_SLOTS

    # ------------------------------------------------------------------
    # Club occupancy / utilization
    # ------------------------------------------------------------------

    async def async_get_occupancy(
        self, studio_id: int, zone_id: str = DEFAULT_TIMEZONE
    ) -> ClubOccupancy:
        """Fetch current & historic utilization if revealed by the club."""
        prefix = "/nox/v1" if self.is_member_mode else "/nox/public/v1"
        reveal = await self._request_json(
            "GET",
            f"{prefix}/studios/{studio_id}/utilization/reveal",
            require_auth=self.is_member_mode,
            allow_404=True,
        )
        if not isinstance(reveal, dict) or not bool(reveal.get("value")):
            return ClubOccupancy(revealed=False, level=OccupancyLevel.NOT_PUBLISHED)

        today_raw, active_raw, limits_raw, historic_raw = await asyncio.gather(
            self._request_json(
                "GET",
                f"{prefix}/studios/{studio_id}/utilization/v2/today",
                require_auth=self.is_member_mode,
                allow_404=True,
            ),
            self._request_json(
                "GET",
                f"{prefix}/studios/{studio_id}/utilization/v2/active-checkin",
                require_auth=self.is_member_mode,
                allow_404=True,
            ),
            self._request_json(
                "GET",
                f"{prefix}/studios/{studio_id}/utilization/v2/indicator/limits",
                require_auth=self.is_member_mode,
                allow_404=True,
            ),
            self._request_json(
                "GET",
                f"{prefix}/studios/{studio_id}/utilization/v2/historic/week",
                require_auth=self.is_member_mode,
                allow_404=True,
            ),
        )

        today_bars: list[UtilizationHour] = []
        current_pct: int | None = None
        if isinstance(today_raw, list):
            for row in today_raw:
                if not isinstance(row, dict):
                    continue
                st = parse_magicline_datetime(row.get("startTime"), zone_id)
                pct = row.get("percentage")
                if st is None or not isinstance(pct, (int, float)):
                    continue
                is_cur = bool(row.get("current"))
                bar = UtilizationHour(
                    hour=st.hour, percentage=round(pct), is_current=is_cur
                )
                today_bars.append(bar)
                if is_cur:
                    current_pct = bar.percentage

        active_checkins: int | None = None
        if isinstance(active_raw, dict):
            if isinstance(active_raw.get("value"), int):
                active_checkins = active_raw["value"]
            elif isinstance(active_raw.get("count"), int):
                active_checkins = active_raw["count"]

        low_limit: int | None = None
        normal_limit: int | None = None
        if isinstance(limits_raw, dict):
            val = limits_raw.get("value") if isinstance(limits_raw.get("value"), dict) else limits_raw
            if isinstance(val.get("utilizationIndicatorLowLimitPercentage"), (int, float)):
                low_limit = int(val["utilizationIndicatorLowLimitPercentage"])
            if isinstance(val.get("utilizationIndicatorNormalLimitPercentage"), (int, float)):
                normal_limit = int(val["utilizationIndicatorNormalLimitPercentage"])

        level = OccupancyLevel.NOT_PUBLISHED
        if current_pct is not None:
            low_t = low_limit if low_limit is not None else 33
            norm_t = normal_limit if normal_limit is not None else 66
            if current_pct > norm_t:
                level = OccupancyLevel.HIGH
            elif current_pct < low_t:
                level = OccupancyLevel.LOW
            else:
                level = OccupancyLevel.NORMAL

        historic_by_day: dict[str, tuple[UtilizationHour, ...]] = {}
        if isinstance(historic_raw, dict) and isinstance(historic_raw.get("days"), dict):
            for day_name, entries in historic_raw["days"].items():
                if not isinstance(entries, list):
                    continue
                bars: list[UtilizationHour] = []
                for row in entries:
                    if not isinstance(row, dict):
                        continue
                    hour = row.get("hour")
                    if hour is None and isinstance(row.get("startTime"), str):
                        dt = parse_magicline_datetime(row["startTime"], zone_id)
                        hour = dt.hour if dt else None
                    pct = row.get("percentage")
                    if isinstance(hour, int) and isinstance(pct, (int, float)):
                        bars.append(
                            UtilizationHour(
                                hour=hour,
                                percentage=round(pct),
                                is_historic=True,
                            )
                        )
                if bars:
                    historic_by_day[str(day_name).upper()] = tuple(
                        sorted(bars, key=lambda b: b.hour)
                    )

        return ClubOccupancy(
            revealed=True,
            current_percentage=current_pct,
            level=level,
            active_checkins=active_checkins,
            low_limit=low_limit,
            normal_limit=normal_limit,
            today_hourly=tuple(sorted(today_bars, key=lambda b: b.hour)),
            historic_weekday_hourly=historic_by_day,
        )

    # ------------------------------------------------------------------
    # Courses / group classes
    # ------------------------------------------------------------------

    async def async_get_courses(
        self,
        studio_id: int,
        *,
        start_day: date | None = None,
        days: int = 14,
        zone_id: str = DEFAULT_TIMEZONE,
    ) -> list[CourseSession]:
        """Fetch group classes for a club over the requested date range."""
        tz = parse_zone(zone_id)
        first_day = start_day or datetime.now(tz).date()
        last_day = first_day + timedelta(days=max(1, days) - 1)
        prefix = "/nox/v2" if self.is_member_mode else "/nox/public/v2"
        data = await self._request_json(
            "GET",
            f"{prefix}/bookableitems/courses/with-canceled",
            params={
                "organizationUnitIds": str(studio_id),
                "startDate": first_day.isoformat(),
                "endDate": last_day.isoformat(),
            },
            require_auth=self.is_member_mode,
        )
        if not isinstance(data, list):
            raise PlanetFitnessUnexpectedResponseError("Courses payload is not a list")

        sessions: list[CourseSession] = []
        for item in data:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            cid = int(item["id"])
            bid = int(item["benefitId"]) if item.get("benefitId") is not None else None
            name = str(item.get("name") or "Clase").strip()
            desc = str(item["description"]).strip() if item.get("description") else None
            booked = (
                item["bookedParticipants"]
                if isinstance(item.get("bookedParticipants"), int)
                else None
            )
            max_p = (
                item["maxParticipants"]
                if isinstance(item.get("maxParticipants"), int)
                else None
            )
            wl_active = bool(item.get("waitingListActive", False))
            canceled = bool(item.get("canceled") or item.get("appointmentStatus") == "CANCELED")
            for slot in item.get("slots") or []:
                if not isinstance(slot, dict):
                    continue
                st = parse_magicline_datetime(slot.get("startDateTime"), zone_id)
                en = parse_magicline_datetime(slot.get("endDateTime"), zone_id)
                if not st or not en:
                    continue
                st_studio = slot.get("studio") if isinstance(slot.get("studio"), dict) else {}
                sessions.append(
                    CourseSession(
                        course_id=cid,
                        benefit_id=bid,
                        name=name,
                        start=st,
                        end=en,
                        studio_id=int(st_studio.get("id", studio_id)),
                        studio_name=str(st_studio.get("name") or f"Club {studio_id}"),
                        description=desc,
                        booked_participants=booked,
                        max_participants=max_p,
                        waiting_list_active=wl_active,
                        canceled=canceled,
                        bookable=bool(slot.get("bookable", not canceled)),
                    )
                )
        return sorted(sessions, key=lambda c: (c.start, c.course_id))

    # ------------------------------------------------------------------
    # Member bookings ("Mis reservas") & authorized writes
    # ------------------------------------------------------------------

    async def async_get_bookings(
        self, *, limit: int = 100, zone_id: str = DEFAULT_TIMEZONE
    ) -> list[MemberBooking]:
        """Fetch upcoming member reservations from Mis reservas."""
        data = await self._request_json(
            "GET",
            "/v1/aggregated/calendaritems/current",
            params={"limit": str(limit)},
            require_auth=True,
            allow_404=True,
        )
        if data is None:
            data = await self._request_json(
                "GET",
                "/nox/v1/calendar/current",
                params={"limit": str(limit)},
                require_auth=True,
            )
        if not isinstance(data, list):
            raise PlanetFitnessUnexpectedResponseError("Bookings payload is not a list")

        bookings: list[MemberBooking] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("itemType") or "APPOINTMENT")
            if item_type == "WORKOUT":
                continue
            start = parse_magicline_datetime(item.get("startDateTime"), zone_id)
            end = parse_magicline_datetime(item.get("endDateTime"), zone_id)
            if not start or not end:
                continue
            raw_uuid = item.get("uuid") or item.get("id")
            if raw_uuid is None:
                continue
            numeric_id: int | None = None
            if isinstance(item.get("id"), int):
                numeric_id = item["id"]
            elif isinstance(item.get("calendarItemId"), int):
                numeric_id = item["calendarItemId"]
            studio = item.get("studio") if isinstance(item.get("studio"), dict) else {}
            bookings.append(
                MemberBooking(
                    booking_id=str(raw_uuid),
                    numeric_id=numeric_id,
                    title=str(item.get("title") or item.get("name") or "Reserva").strip(),
                    item_type=item_type,
                    start=start,
                    end=end,
                    studio_id=int(studio["id"]) if studio.get("id") is not None else None,
                    studio_name=str(studio["name"]) if studio.get("name") else None,
                    status=str(item.get("status") or item.get("customerStatus") or "BOOKED"),
                    cancelable=(
                        bool(item["cancelable"])
                        if isinstance(item.get("cancelable"), bool)
                        else None
                    ),
                )
            )
        return sorted(bookings, key=lambda b: (b.start, b.booking_id))

    async def async_get_cancellation_rule(
        self, calendar_item_id: int, zone_id: str = DEFAULT_TIMEZONE
    ) -> CancellationRule:
        """Check cancellation policy before cancelling a booking."""
        data = await self._request_json(
            "GET",
            f"/nox/v1/calendar/{calendar_item_id}/cancelationruleinfo",
            require_auth=True,
            allow_404=True,
        )
        if not isinstance(data, dict):
            return CancellationRule(can_cancel=True)
        after_deadline = bool(data.get("afterLastPossibleCancelationDate"))
        cancel_type = (
            str(data["cancelationType"]) if data.get("cancelationType") else None
        )
        can_cancel = not (
            after_deadline and cancel_type == "CANCELATION_AFTER_LATEST_NOT_POSSIBLE"
        )
        return CancellationRule(
            can_cancel=can_cancel,
            cancelation_type=cancel_type,
            last_possible_cancelation=parse_magicline_datetime(
                data.get("lastPossibleCancelationDate"), zone_id
            ),
        )

    async def async_book_single_appointment(
        self,
        *,
        studio_id: int,
        benefit_id: int,
        start_datetime: str,
        end_datetime: str,
        resource_ids: list[int],
    ) -> dict[str, Any]:
        """Book a single appointment (never retried automatically)."""
        payload = {
            "benefitId": benefit_id,
            "startDateTime": start_datetime,
            "endDateTime": end_datetime,
            "resourceIds": resource_ids,
            "studioId": studio_id,
        }
        result = await self._request_json(
            "POST",
            "/nox/v1/calendar/booksingle",
            json_body=payload,
            require_auth=True,
            allow_retry=False,
        )
        return result if isinstance(result, dict) else {"raw": result}

    async def async_book_course(
        self, *, course_appointment_id: int, waiting_list: bool = False
    ) -> dict[str, Any]:
        """Book a group class (never retried automatically)."""
        payload = {
            "courseAppointmentId": course_appointment_id,
            "expectedCustomerStatus": "WAITING_LIST" if waiting_list else "BOOKED",
        }
        result = await self._request_json(
            "POST",
            "/nox/v1/calendar/bookcourse",
            json_body=payload,
            require_auth=True,
            allow_retry=False,
        )
        return result if isinstance(result, dict) else {"raw": result}

    async def async_cancel_booking(
        self, booking_id: str, numeric_id: int | None = None
    ) -> None:
        """Cancel a booking (never retried automatically)."""
        if numeric_id is not None and booking_id == str(numeric_id):
            path = f"/nox/v1/calendar/{numeric_id}"
        else:
            path = f"/v1/aggregated/calendaritems/{booking_id}"
        await self._request_json(
            "DELETE",
            path,
            require_auth=True,
            allow_retry=False,
        )

    # ------------------------------------------------------------------
    # Attendance history (optional, member-only)
    # ------------------------------------------------------------------

    async def async_get_attendance_summary(
        self, zone_id: str = DEFAULT_TIMEZONE
    ) -> AttendanceSummary:
        """Fetch privacy-preserving attendance statistics from check-in history."""
        tz = parse_zone(zone_id)
        today = datetime.now(tz).date()
        start_year = date(today.year, 1, 1)
        start_query = min(start_year, today - timedelta(days=365))

        data = await self._request_json(
            "GET",
            "/nox/v1/studios/checkin/history/report",
            params={
                "from": start_query.isoformat(),
                "to": today.isoformat(),
            },
            require_auth=True,
            allow_404=True,
        )
        if not isinstance(data, list):
            return AttendanceSummary(
                visits_30_days=0,
                visits_year=0,
                current_week_streak=0,
                last_visit_date=None,
                checked_at=datetime.now(UTC),
            )

        visit_dates: list[date] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            d = (
                parse_magicline_date(row.get("date"))
                or parse_magicline_date(row.get("checkinTime"))
            )
            if d:
                visit_dates.append(d)

        cutoff_30 = today - timedelta(days=30)
        visits_30 = sum(1 for d in visit_dates if d >= cutoff_30)
        visits_year = sum(1 for d in visit_dates if d.year == today.year)
        last_visit = max(visit_dates) if visit_dates else None

        # Weekly streak: consecutive ISO weeks with >=1 visit ending this or last week
        visited_weeks = {d.isocalendar()[:2] for d in visit_dates}
        streak = 0
        cursor_day = today
        if cursor_day.isocalendar()[:2] not in visited_weeks:
            cursor_day -= timedelta(days=7)
        while cursor_day.isocalendar()[:2] in visited_weeks:
            streak += 1
            cursor_day -= timedelta(days=7)

        return AttendanceSummary(
            visits_30_days=visits_30,
            visits_year=visits_year,
            current_week_streak=streak,
            last_visit_date=last_visit,
            checked_at=datetime.now(UTC),
        )
