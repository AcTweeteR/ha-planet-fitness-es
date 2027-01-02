"""Isolated async HTTP client for Planet Fitness España (miembro.planetfitness.es).

Protocol conventions for MySports/Magicline session login, active check-ins, and
courses endpoints draw from homeassistant-MySports (MIT License, Copyright 2026 Jonas),
rewritten completely for async aiohttp against Spain's official white-label portal
https://miembro.planetfitness.es with dynamic tenant discovery, per-client cookie
isolation, TLS verification, strict concurrency limiting, static metadata caching,
Retry-After handling, strict pricing/cancellation parsing, and zero retries on writes.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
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
    STATIC_CACHE_TTL_HOURS,
)
from .hours import build_club_hours
from .models import (
    AppointmentSlot,
    AttendanceSummary,
    BenefitAvailability,
    BenefitSummary,
    BookingsFetchResult,
    BookingStatus,
    CancellationPolicyStatus,
    CancellationRule,
    ClosingPeriod,
    ClubOccupancy,
    CostClassification,
    CourseSession,
    MemberBooking,
    MembershipSummary,
    OccupancyLevel,
    OpeningHourEntry,
    PricingInfo,
    SlotAvailabilityStatus,
    StudioDetail,
    StudioSummary,
    UtilizationHour,
    WhitelabelConfig,
    build_portal_url,
    opaque_hash,
    parse_booking_status,
    parse_currency,
    parse_decimal_amount,
    parse_hhmm_strict,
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
    if not header_value or not isinstance(header_value, str):
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            target = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if target is None:
            return None
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        delta = (target.astimezone(UTC) - datetime.now(UTC)).total_seconds()
        return max(0.0, delta)
    if not math.isfinite(seconds) or seconds < 0.0:
        return None
    return seconds


def _ensure_official_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != PORTAL_ALLOWED_HOST:
        raise PlanetFitnessError("Refusing request to non-official host")


_FREE_CANCELATION_TYPES: frozenset[str] = frozenset(
    {
        "FREE_CANCELATION",
        "CANCELATION_POSSIBLE",
        "CANCELATION_ALLOWED",
        "CANCELATION_AFTER_LATEST_NOT_POSSIBLE",
    }
)
_PENALTY_CANCELATION_TYPES: frozenset[str] = frozenset(
    {
        "CANCELATION_WITH_FEE",
        "CANCELATION_WITH_PENALTY",
        "LATE_CANCELATION_WITH_FEE",
        "CANCELATION_AFTER_LATEST_WITH_PENALTY",
    }
)
_FORBIDDEN_CANCELATION_TYPES: frozenset[str] = frozenset(
    {
        "CANCELATION_NOT_POSSIBLE",
        "NOT_CANCELABLE",
        "CANCELATION_PROHIBITED",
    }
)
_KNOWN_CANCELATION_TYPES: frozenset[str] = (
    _FREE_CANCELATION_TYPES
    | _PENALTY_CANCELATION_TYPES
    | _FORBIDDEN_CANCELATION_TYPES
)

_FREE_BOOKING_STATES: frozenset[str] = frozenset({"FREE", "NO_CHARGE"})
# MEMBER_ONLY describes eligibility, never the price or remaining allowance.
_INCLUDED_BOOKING_STATES: frozenset[str] = frozenset({"MEMBER_ONLY"})
_CONTINGENT_BOOKING_STATES: frozenset[str] = frozenset(
    {"CONTINGENT", "CREDIT", "VOUCHER", "PASS", "REQUIRES_CONTINGENT"}
)
_CONTINGENT_BOOL_KEYS: tuple[str, ...] = (
    "contingent",
    "requiresContingent",
    "usageRequiresContingent",
    "consumesContingent",
    "contingentUsage",
    "voucherRequired",
)


def _extract_money_pair(obj: Any) -> tuple[Decimal | None, str | None, bool]:
    """Extract (exact_decimal_amount, validated_currency, was_present) strictly fail-closed."""
    if obj is None:
        return None, None, False
    if not isinstance(obj, dict):
        return None, None, True
    gross: Decimal | None = None
    if "grossPrice" in obj and obj["grossPrice"] is not None:
        gross = parse_decimal_amount(obj["grossPrice"])
        if gross is None:
            return None, None, True
    amt: Decimal | None = None
    if "amount" in obj and obj["amount"] is not None:
        amt = parse_decimal_amount(obj["amount"])
        if amt is None:
            return None, None, True
    if gross is not None and amt is not None:
        final_amt: Decimal | None = max(gross, amt)
    else:
        final_amt = gross if gross is not None else amt

    has_cur = "currency" in obj and obj["currency"] is not None
    has_code = "currencyCode" in obj and obj["currencyCode"] is not None
    cur_val = parse_currency(obj["currency"]) if has_cur else None
    code_val = parse_currency(obj["currencyCode"]) if has_code else None
    if has_cur and cur_val is None:
        return None, None, True
    if has_code and code_val is None:
        return None, None, True
    if has_cur and has_code and cur_val != code_val:
        return None, None, True
    final_currency = cur_val if has_cur else code_val
    return final_amt, final_currency, True


def _parse_pricing_info(
    booking_info: Any,
    *,
    booking_option_type: str | None = None,
) -> PricingInfo:
    """Parse provider pricing strictly; never assume unknown pricing or unknown currency is free."""
    consumes_contingent = booking_option_type == "USAGE_REQUIRES_CONTINGENT"

    if not isinstance(booking_info, dict):
        if consumes_contingent:
            return PricingInfo(
                classification=CostClassification.CONTINGENT_REQUIRED,
                consumes_contingent=True,
            )
        return PricingInfo(classification=CostClassification.UNKNOWN)

    usable = booking_info.get("usable")
    if usable is False:
        return PricingInfo(
            classification=CostClassification.NOT_AVAILABLE,
            consumes_contingent=consumes_contingent,
        )

    raw_state = booking_info.get("state")
    state = (
        raw_state.strip().upper()
        if isinstance(raw_state, str) and raw_state.strip()
        else None
    )
    for key in _CONTINGENT_BOOL_KEYS:
        if key not in booking_info or booking_info[key] is None:
            continue
        val = booking_info[key]
        if not isinstance(val, bool):
            return PricingInfo(
                classification=CostClassification.UNKNOWN,
                consumes_contingent=True,
            )
        if val:
            consumes_contingent = True
    if state in _CONTINGENT_BOOKING_STATES:
        consumes_contingent = True

    if (
        (booking_option_type is not None and booking_option_type != "USAGE_REQUIRES_CONTINGENT")
        or ("usable" in booking_info and usable is not True)
        or (consumes_contingent and booking_info.get("consumesContingent") is False)
        or (state in _INCLUDED_BOOKING_STATES and (
            usable is not True
            or (not consumes_contingent and booking_info.get("consumesContingent") is not False)
        ))
    ):
        # Magicline member-only appointments omit both money and contingent flags:
        # keep classification UNKNOWN (auto-book stays blocked), but flag interactive eligibility.
        is_member_unpriced = (
            state in _INCLUDED_BOOKING_STATES
            and usable is True
            and booking_option_type is None
            and not consumes_contingent
            and booking_info.get("consumesContingent") is None
            and booking_info.get("money") is None
            and booking_info.get("priceAndTaxInformation") is None
        )
        return PricingInfo(
            consumes_contingent=consumes_contingent,
            member_only_unpriced=is_member_unpriced,
        )

    money_amount, money_currency, has_money = _extract_money_pair(
        booking_info.get("money")
    )
    tax_amount, tax_currency, has_tax = _extract_money_pair(
        booking_info.get("priceAndTaxInformation")
    )

    if has_money or has_tax:
        if has_money and (money_amount is None or money_currency is None):
            return PricingInfo(
                classification=CostClassification.UNKNOWN,
                consumes_contingent=consumes_contingent,
            )
        if has_tax and (tax_amount is None or tax_currency is None):
            return PricingInfo(
                classification=CostClassification.UNKNOWN,
                consumes_contingent=consumes_contingent,
            )
        if has_money and has_tax:
            if money_currency != tax_currency:
                return PricingInfo(
                    classification=CostClassification.UNKNOWN,
                    consumes_contingent=consumes_contingent,
                )
            final_amount = max(money_amount, tax_amount)  # type: ignore[type-var]
            final_currency = tax_currency
            tax_included = True
        elif has_tax:
            final_amount = tax_amount
            final_currency = tax_currency
            tax_included = True
        else:
            final_amount = money_amount
            final_currency = money_currency
            tax_included = None

        assert final_amount is not None and final_currency is not None
        if final_amount == Decimal(0):
            if state in _CONTINGENT_BOOKING_STATES or (
                consumes_contingent and state is None
            ):
                classification = CostClassification.CONTINGENT_REQUIRED
            elif state in _FREE_BOOKING_STATES:
                classification = CostClassification.FREE
            elif state in _INCLUDED_BOOKING_STATES:
                classification = CostClassification.INCLUDED_IN_MEMBERSHIP
            else:
                # Zero amount without a verified free/member/contingent state is UNKNOWN
                return PricingInfo(
                    classification=CostClassification.UNKNOWN,
                    consumes_contingent=consumes_contingent,
                    tax_included=tax_included,
                )
        else:
            classification = CostClassification.PAID
        return PricingInfo(
            classification=classification,
            amount=final_amount,
            currency=final_currency,
            consumes_contingent=consumes_contingent,
            tax_included=tax_included,
        )

    if usable is True and state in _FREE_BOOKING_STATES:
        return PricingInfo(
            classification=CostClassification.FREE,
            amount=Decimal("0.00"),
            currency=None,
            consumes_contingent=consumes_contingent,
        )
    if usable is True and state in _CONTINGENT_BOOKING_STATES:
        return PricingInfo(
            classification=CostClassification.CONTINGENT_REQUIRED,
            amount=None,
            currency=None,
            consumes_contingent=True,
        )

    return PricingInfo(
        classification=CostClassification.UNKNOWN,
        consumes_contingent=consumes_contingent,
    )


def _positive_id(value: Any) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("Invalid numeric identifier")
    return value


def _consistent_id(*values: Any) -> int | None:
    ids = {_positive_id(value) for value in values if value is not None}
    if len(ids) > 1:
        raise ValueError("Contradictory identifiers")
    return next(iter(ids), None)


def _valid_id_token(token: str) -> bool:
    return (
        bool(token)
        and token.isascii()
        and token.replace("-", "").replace("_", "").isalnum()
        and not token.startswith("-")
    )


def _booking_identifiers(item: dict[str, Any]) -> tuple[str, int | None]:
    """Accept an opaque booking identifier (including <tenant>:<id>) and/or a consistent numeric alias."""
    numeric_id = _consistent_id(item.get("id"), item.get("calendarItemId"))
    opaque_id: str | None = None
    for key in ("uuid", "bookingId"):
        raw = item.get(key)
        if raw is None:
            continue
        if isinstance(raw, int) or (
            isinstance(raw, str) and raw.isascii() and raw.isdecimal()
        ):
            numeric_id = _consistent_id(numeric_id, raw)
        elif isinstance(raw, str) and ":" in raw:
            parts = raw.split(":")
            if (
                len(parts) != 2
                or not _valid_id_token(parts[0])
                or not _valid_id_token(parts[1])
                or opaque_id not in (None, raw)
            ):
                raise ValueError("Invalid booking identifier")
            if parts[1].isdecimal():
                numeric_id = _consistent_id(numeric_id, parts[1])
            opaque_id = raw
        elif (
            isinstance(raw, str)
            and _valid_id_token(raw)
            and opaque_id in (None, raw)
        ):
            opaque_id = raw
        else:
            raise ValueError("Invalid booking identifier")
    if opaque_id is None and numeric_id is None:
        raise ValueError("Missing booking identifier")
    return opaque_id or str(numeric_id), numeric_id


def _extract_resource_ids(entry: dict[str, Any]) -> tuple[int, ...]:
    ids: set[int] = set()
    for key in ("locations", "employees"):
        resources = entry.get(key)
        if resources is None:
            continue
        if not isinstance(resources, list):
            raise ValueError("Malformed resource list")
        for resource in resources:
            if not isinstance(resource, dict):
                raise ValueError("Malformed resource")
            ids.add(_positive_id(resource.get("id")))
    raw = entry.get("resourceIds")
    if raw is not None:
        if not isinstance(raw, list):
            raise ValueError("Malformed resource IDs")
        supplied = {_positive_id(value) for value in raw}
        if ids and ids != supplied:
            raise ValueError("Contradictory resource IDs")
        ids = supplied
    return tuple(sorted(ids))


class PlanetFitnessClient:
    """Async API client strictly scoped to https://miembro.planetfitness.es."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str | None = None,
        password: str | None = None,
        base_url: str = PORTAL_BASE_URL,
        *,
        owns_session: bool = False,
        expected_account_hash: str | None = None,
    ) -> None:
        _ensure_official_url(base_url)
        self._session = session
        self._owns_session = owns_session
        self._base_url = base_url.rstrip("/")
        self._email = email.strip() if email else None
        self._password = password
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        self._auth_lock = asyncio.Lock()
        self._account_lock = asyncio.Lock()
        self._expected_account_hash = expected_account_hash
        self._verified_generation: int | None = None
        self._auth_generation: int = 0
        self._whitelabel: WhitelabelConfig | None = None
        self._authenticated_until: datetime | None = None
        self._bearer_token: str | None = None
        self._cookies: dict[str, str] = {}
        self._studio_detail_cache: dict[int, tuple[datetime, StudioDetail]] = {}
        self._occupancy_static_cache: dict[
            int,
            tuple[
                datetime,
                bool,
                tuple[int | None, int | None],
                dict[str, tuple[UtilizationHour, ...]],
            ],
        ] = {}
        self._booking_detail_cache: dict[int, tuple[datetime, dict[str, Any]]] = {}
        self.request_count: int = 0
        self.last_bookings_truncated: bool = False
        self._inflight_availability: dict[
            tuple[int, int, date, int], asyncio.Task[BenefitAvailability]
        ] = {}

    @property
    def is_member_mode(self) -> bool:
        return bool(self._email and self._password)

    async def async_close(self) -> None:
        """Clear in-memory auth state/caches and detach owned temporary sessions.

        Home Assistant-managed sessions created via ``async_create_clientsession``
        must never have ``close()`` called directly (which emits a frame warning
        and tears down the shared connector); ``detach()`` releases the session
        cleanly while leaving HA's connector intact.
        """
        self._bearer_token = None
        self._authenticated_until = None
        self._cookies.clear()
        pending_tasks = [
            task for task in self._inflight_availability.values() if not task.done()
        ]
        self._inflight_availability.clear()
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        self.clear_caches()
        if self._owns_session and not self._session.closed:
            detach = getattr(self._session, "detach", None)
            if callable(detach):
                detach()
            else:
                await self._session.close()

    def clear_caches(self) -> None:
        """Invalidate cached static metadata (e.g. after reauth/reconfigure)."""
        self._studio_detail_cache.clear()
        self._occupancy_static_cache.clear()
        self._booking_detail_cache.clear()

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

    async def async_login(
        self, force: bool = False, *, failed_generation: int | None = None
    ) -> None:
        """Authenticate against https://miembro.planetfitness.es/login (stampede-safe)."""
        if not self.is_member_mode:
            raise PlanetFitnessAuthError("Member credentials are not configured")

        async with self._auth_lock:
            now = datetime.now(UTC)
            # If another concurrent caller already refreshed auth after our 401, reuse it
            if (
                failed_generation is not None
                and self._auth_generation > failed_generation
                and self._authenticated_until is not None
                and now < self._authenticated_until
            ):
                return
            if (
                not force
                and failed_generation is None
                and self._authenticated_until is not None
                and now < self._authenticated_until
            ):
                return

            await self.async_discover_whitelabel()
            # Clear stale token/cookies before re-authenticating
            self._bearer_token = None
            self._authenticated_until = None
            self._cookies.clear()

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
                        url, json=payload, headers=headers, timeout=timeout,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status == 401:
                            raise PlanetFitnessAuthError(
                                "Invalid Planet Fitness credentials"
                            )
                        if resp.status == 403:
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
                        for name, morsel in resp.cookies.items():
                            self._cookies[name] = morsel.value
                        auth_hdr = resp.headers.get("Authorization", "")
                        if auth_hdr.lower().startswith("bearer "):
                            self._bearer_token = auth_hdr.split(" ", 1)[1].strip()
                        else:
                            # Handle Transfer-Encoding: chunked where content_length is None
                            raw_body = (await resp.text()).strip()
                            if raw_body:
                                with contextlib.suppress(ValueError, TypeError):
                                    parsed_body = json.loads(raw_body)
                                    if isinstance(parsed_body, dict) and isinstance(
                                        parsed_body.get("token"), str
                                    ):
                                        self._bearer_token = parsed_body["token"]
            except (TimeoutError, aiohttp.ClientError) as err:
                raise PlanetFitnessTransientError(
                    f"Connection error during login: {err.__class__.__name__}"
                ) from err

            self._auth_generation += 1
            self._authenticated_until = now + timedelta(hours=SESSION_TTL_HOURS)

    def _identity_hash(self, info: Any) -> str:
        # Membership must be witnessed by the provider, never inferred from login text.
        if not isinstance(info, dict):
            raise PlanetFitnessAuthError("Missing authenticated member profile")
        has_id = info.get("id") is not None
        raw = info.get("id" if has_id else "uuid")
        valid_string = (
            isinstance(raw, str) and 0 < len(raw) <= 256
            and raw.isascii() and raw.replace("-", "").replace("_", "").isalnum()
            and not raw.startswith("-") and (not raw.isdecimal() or int(raw) > 0)
        )
        valid_integer = has_id and isinstance(raw, int) and not isinstance(raw, bool) and raw > 0
        if not (valid_string or valid_integer):
            raise PlanetFitnessAuthError("Invalid authenticated member identity")
        identity = f"uid:{raw}" if has_id else f"uuid:{raw}"
        tenant = self._whitelabel.tenant_name if self._whitelabel else DEFAULT_TENANT
        return opaque_hash(f"{tenant}:{identity}")

    async def _verify_session_account(self) -> None:
        """Share one account verification across callers of the same login."""
        async with self._account_lock:
            if not self._expected_account_hash:
                raise PlanetFitnessAuthError("Missing account binding; reauthenticate")
            generation = self._auth_generation
            if generation == self._verified_generation:
                return
            info = await self._request_json("GET", "/v1/me/info", require_auth=True)
            actual = self._identity_hash(info)
            if generation != self._auth_generation or actual != self._expected_account_hash:
                raise PlanetFitnessAuthError("Member identity could not be verified")
            self._verified_generation = generation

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
        allow_403: bool = False,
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

        check_account = (
            require_auth and path != "/v1/me/info" and self._expected_account_hash is not None
        )
        for attempt in range(max_attempts):
            if check_account:
                await self._verify_session_account()
            auth_gen_before = self._auth_generation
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
            req_kwargs: dict[str, Any] = {
                "params": params,
                "json": json_body,
                "headers": headers,
                "cookies": self._cookies.copy() or None,
                "timeout": timeout,
                "allow_redirects": False,
            }
            if is_write:
                dispatched = False

                async def _one_shot_write_guard(req: Any, handler: Any) -> Any:
                    nonlocal dispatched
                    if dispatched:
                        raise PlanetFitnessError(
                            "Blocked duplicate transport replay on write request"
                        )
                    dispatched = True
                    return await handler(req)

                req_kwargs["middlewares"] = (_one_shot_write_guard,)

            needs_reauth = False
            retry_sleep: float | None = None
            try:
                async with self._semaphore:
                    if check_account and (
                        auth_gen_before != self._auth_generation
                        or self._authenticated_until is None
                    ):
                        raise PlanetFitnessAuthError("Session changed before dispatch")
                    self.request_count += 1
                    async with self._session.request(
                        method, url, **req_kwargs
                    ) as resp:
                        for name, morsel in resp.cookies.items():
                            self._cookies[name] = morsel.value

                        if 300 <= resp.status < 400:
                            raise PlanetFitnessError(f"Unexpected redirect HTTP {resp.status}")

                        if resp.status == 401:
                            if require_auth and not reauth_attempted and not is_write:
                                reauth_attempted = True
                                needs_reauth = True
                            else:
                                # Do not acquire the login lock inside the semaphore.
                                if self._auth_generation == auth_gen_before:
                                    self._authenticated_until = None
                                raise PlanetFitnessAuthError(
                                    "Authentication expired or invalid"
                                )
                        elif resp.status == 403:
                            if allow_403:
                                return None
                            raise PlanetFitnessPermissionError(
                                f"Access forbidden for {path}"
                            )
                        elif resp.status == 404 and allow_404:
                            return None
                        elif resp.status == 429:
                            retry_after = _parse_retry_after(
                                resp.headers.get("Retry-After")
                            )
                            if attempt < max_attempts - 1 and (
                                retry_after is None or retry_after <= 15.0
                            ):
                                retry_sleep = (
                                    retry_after
                                    if retry_after is not None
                                    else self._backoff_delay(attempt)
                                )
                            else:
                                raise PlanetFitnessRateLimitError(
                                    f"Rate limited on {path}", retry_after=retry_after
                                )
                        elif resp.status >= 500:
                            if attempt < max_attempts - 1:
                                retry_sleep = self._backoff_delay(attempt)
                            else:
                                raise PlanetFitnessTransientError(
                                    f"Provider returned HTTP {resp.status} on {path}"
                                )
                        elif resp.status == 204:
                            return None
                        elif resp.status >= 400:
                            raise PlanetFitnessError(
                                f"Request {method} {path} failed with HTTP {resp.status}"
                            )
                        else:
                            text = await resp.text()
                            if not text.strip():
                                return None
                            try:
                                return json.loads(text)
                            except ValueError as err:
                                raise PlanetFitnessUnexpectedResponseError(
                                    f"Malformed JSON from {path}"
                                ) from err

                # Perform re-authentication & backoff OUTSIDE self._semaphore to prevent deadlock!
                if needs_reauth:
                    await self.async_login(failed_generation=auth_gen_before)
                    continue
                if retry_sleep is not None:
                    await asyncio.sleep(retry_sleep)
                    continue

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

    async def async_get_studio_detail(
        self, studio_id: int, *, use_cache: bool = True
    ) -> StudioDetail:
        """Fetch studio details including opening hours and closures (cached 6h)."""
        now = datetime.now(UTC)
        cached = self._studio_detail_cache.get(studio_id)
        if (
            use_cache
            and cached is not None
            and now - cached[0] < timedelta(hours=STATIC_CACHE_TTL_HOURS)
        ):
            return cached[1]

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

        detail = StudioDetail(
            studio_id=int(data["id"]),
            name=str(data.get("name") or f"Club {studio_id}").strip(),
            zone_id=str(data.get("zoneId") or DEFAULT_TIMEZONE),
            opening_hours=tuple(opening),
            closing_periods=tuple(closing),
        )
        self._studio_detail_cache[studio_id] = (now, detail)
        return detail

    async def async_verify_member_account(self) -> tuple[str, int | None]:
        """Verify member credentials and return (opaque_account_hash, home_studio_id).

        Personal identifiers (name, email, member number) are never returned or stored.
        """
        await self.async_login(force=True)
        info = await self._request_json("GET", "/v1/me/info", require_auth=True)
        home_studio_id: int | None = None
        account_hash = self._identity_hash(info)
        if isinstance(info, dict):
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

        return account_hash, home_studio_id

    async def async_get_membership_summary(self) -> MembershipSummary | None:
        """Fetch optional non-sensitive membership summary (plan name & renewal date)."""
        if not self.is_member_mode:
            return None
        data = await self._request_json(
            "GET",
            "/nox/v1/customercenter/contract/active/main",
            require_auth=True,
            allow_404=True,
            allow_403=True,
        )
        if not isinstance(data, dict):
            return None
        plan_name = (
            str(data["rateName"]).strip()
            if isinstance(data.get("rateName"), str) and data["rateName"].strip()
            else (
                str(data["name"]).strip()
                if isinstance(data.get("name"), str) and data["name"].strip()
                else None
            )
        )
        renewal = (
            parse_magicline_date(data.get("endDate"))
            or parse_magicline_date(data.get("nextRenewalDate"))
            or parse_magicline_date(data.get("lastPossibleCancelationDate"))
        )
        return MembershipSummary(plan_name=plan_name, renewal_date=renewal, active=True)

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
                        item["duration"]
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
        bypass_coalesce: bool = False,
    ) -> BenefitAvailability:
        """Query PF Cuts / appointment availability chunked to <=7-day provider windows."""
        zone_id = studio_detail.zone_id if studio_detail else DEFAULT_TIMEZONE
        tz = parse_zone(zone_id)
        now = datetime.now(tz)
        first_day = start_day or now.date()
        eff_horizon = max(1, horizon_days)
        if bypass_coalesce:
            return await self._fetch_benefit_availability_uncached(
                studio_id,
                benefit_id,
                horizon_days=eff_horizon,
                studio_detail=studio_detail,
                benefit_name=benefit_name,
                first_day=first_day,
                zone_id=zone_id,
                now=now,
            )
        coalesce_key = (studio_id, benefit_id, first_day, eff_horizon)
        existing_task = self._inflight_availability.get(coalesce_key)
        if existing_task is not None and not existing_task.done():
            return await asyncio.shield(existing_task)

        async def _run_fetch() -> BenefitAvailability:
            return await self._fetch_benefit_availability_uncached(
                studio_id,
                benefit_id,
                horizon_days=eff_horizon,
                studio_detail=studio_detail,
                benefit_name=benefit_name,
                first_day=first_day,
                zone_id=zone_id,
                now=now,
            )

        task = asyncio.create_task(_run_fetch())
        self._inflight_availability[coalesce_key] = task

        def _cleanup_inflight(done_task: asyncio.Task[BenefitAvailability]) -> None:
            if self._inflight_availability.get(coalesce_key) is done_task:
                self._inflight_availability.pop(coalesce_key, None)

        task.add_done_callback(_cleanup_inflight)
        return await asyncio.shield(task)

    async def _fetch_benefit_availability_uncached(
        self,
        studio_id: int,
        benefit_id: int,
        *,
        horizon_days: int,
        studio_detail: StudioDetail | None,
        benefit_name: str | None,
        first_day: date,
        zone_id: str,
        now: datetime,
    ) -> BenefitAvailability:
        """Fetch availability chunked to <=7-day provider windows."""
        last_day = first_day + timedelta(days=horizon_days - 1)

        prefix = "/nox/v4" if self.is_member_mode else "/nox/public/v4"
        path = f"{prefix}/bookable-items/single-appointment-benefit/{benefit_id}"

        collected_slots: dict[str, AppointmentSlot] = {}
        resolved_name = benefit_name or f"Servicio {benefit_id}"
        category_key: str | None = None
        duration_minutes: int | None = None
        usable: bool | None = None
        pricing: PricingInfo | None = None
        pricing_conflict = False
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
            if payload.get("id") is not None and (
                isinstance(payload["id"], bool) or str(payload["id"]) != str(benefit_id)
            ):
                raise PlanetFitnessUnexpectedResponseError("Unexpected benefit identifier")
            if payload.get("name"):
                resolved_name = str(payload["name"]).strip()
            if payload.get("categoryKey"):
                category_key = str(payload["categoryKey"]).strip()
            if isinstance(payload.get("duration"), int):
                duration_minutes = payload["duration"]
            booking_info = payload.get("bookingInfo")
            raw_opt_type = (
                str(payload["benefitBookingOptionType"])
                if payload.get("benefitBookingOptionType")
                else None
            )
            if isinstance(booking_info, dict) and isinstance(
                booking_info.get("usable"), bool
            ):
                usable = booking_info["usable"]
            chunk_pricing = _parse_pricing_info(
                booking_info, booking_option_type=raw_opt_type
            )
            if pricing is None:
                pricing = chunk_pricing
            elif chunk_pricing != pricing:
                pricing_conflict = True
            if payload.get("upcomingAppointmentDateTime"):
                parsed_up = parse_magicline_datetime(
                    payload["upcomingAppointmentDateTime"], zone_id
                )
                if parsed_up and (upcoming_dt is None or parsed_up < upcoming_dt):
                    upcoming_dt = parsed_up

            for slot in self._parse_slots(
                payload.get("slots"), studio_id, benefit_id, zone_id
            ):
                if not slot.already_booked and slot.start > now:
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
                        if not s.already_booked and s.start > now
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
            category_key=category_key,
            usable=usable,
            pricing=(
                PricingInfo(classification=CostClassification.UNKNOWN)
                if pricing_conflict or pricing is None
                else pricing
            ),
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
            if (
                not start
                or not end
                or not isinstance(raw_start, str)
                or not isinstance(raw_end, str)
            ):
                continue

            studio_obj = entry.get("studio", {})
            if (
                not isinstance(studio_obj, dict)
                or start.astimezone(UTC) >= end.astimezone(UTC)
                or ("bookable" in entry and entry["bookable"] is not True)
                or entry.get("alreadyBooked", False) is not False
                or entry.get("onWaitingList", False) is not False
            ):
                continue
            try:
                _consistent_id(studio_id, studio_obj.get("id"), entry.get("studioId"))
                _consistent_id(benefit_id, entry.get("benefitId"))
                resource_ids = _extract_resource_ids(entry)
            except ValueError:
                continue
            labels: list[str] = [
                emp["displayedName"].strip()
                for emp in entry.get("employees") or []
                if isinstance(emp, dict)
                and isinstance(emp.get("displayedName"), str)
                and emp["displayedName"].strip()
            ]

            slots.append(
                AppointmentSlot(
                    studio_id=studio_id,
                    benefit_id=benefit_id,
                    start=start,
                    end=end,
                    raw_start=raw_start,
                    raw_end=raw_end,
                    resource_ids=resource_ids,
                    resource_label=", ".join(labels) if labels else None,
                    # Slots without an explicit booking flag are informational only.
                    bookable=entry.get("bookable") is True,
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
    # Club occupancy / utilization (with 6h static caching + HH:MM:SS fix)
    # ------------------------------------------------------------------

    async def async_get_occupancy(
        self,
        studio_id: int,
        zone_id: str = DEFAULT_TIMEZONE,
        *,
        club_open: bool | None = None,
        use_cache: bool = True,
    ) -> ClubOccupancy:
        """Fetch current & historic utilization if revealed by the club."""
        prefix = "/nox/v1" if self.is_member_mode else "/nox/public/v1"
        now = datetime.now(UTC)

        cached_static = self._occupancy_static_cache.get(studio_id)
        if (
            use_cache
            and cached_static is not None
            and now - cached_static[0] < timedelta(hours=STATIC_CACHE_TTL_HOURS)
        ):
            _, revealed, (low_limit, normal_limit), historic_by_day = cached_static
        else:
            reveal = await self._request_json(
                "GET",
                f"{prefix}/studios/{studio_id}/utilization/reveal",
                require_auth=self.is_member_mode,
                allow_404=True,
            )
            revealed = isinstance(reveal, dict) and bool(reveal.get("value"))
            low_limit = None
            normal_limit = None
            historic_by_day: dict[str, tuple[UtilizationHour, ...]] = {}
            if revealed:
                limits_raw, historic_raw = await asyncio.gather(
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
                if isinstance(limits_raw, dict):
                    val = (
                        limits_raw.get("value")
                        if isinstance(limits_raw.get("value"), dict)
                        else limits_raw
                    )
                    if isinstance(
                        val.get("utilizationIndicatorLowLimitPercentage"), (int, float)
                    ):
                        low_limit = int(val["utilizationIndicatorLowLimitPercentage"])
                    if isinstance(
                        val.get("utilizationIndicatorNormalLimitPercentage"),
                        (int, float),
                    ):
                        normal_limit = int(
                            val["utilizationIndicatorNormalLimitPercentage"]
                        )
                historic_by_day = self._parse_historic_week(historic_raw, zone_id)

            self._occupancy_static_cache[studio_id] = (
                now,
                revealed,
                (low_limit, normal_limit),
                historic_by_day,
            )

        if not revealed:
            return ClubOccupancy(revealed=False, level=OccupancyLevel.NOT_PUBLISHED)

        # Skip live occupancy polling while the club is explicitly closed
        if club_open is False:
            return ClubOccupancy(
                revealed=True,
                current_percentage=None,
                level=OccupancyLevel.CLOSED,
                active_checkins=None,
                low_limit=low_limit,
                normal_limit=normal_limit,
                today_hourly=(),
                historic_weekday_hourly=historic_by_day,
            )

        today_raw, active_raw = await asyncio.gather(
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
        )

        today_bars: list[UtilizationHour] = []
        current_pct: int | None = None
        current_hour: int | None = None
        if isinstance(today_raw, list):
            parsed_rows: list[tuple[int, int, bool]] = []
            for row in today_raw:
                if not isinstance(row, dict):
                    continue
                hour = self._extract_bar_hour(row, zone_id)
                pct = row.get("percentage")
                if hour is None or not isinstance(pct, (int, float)):
                    continue
                is_cur = bool(row.get("current"))
                rounded = round(pct)
                parsed_rows.append((hour, rounded, is_cur))
                if is_cur:
                    current_pct = rounded
                    current_hour = hour

            cutoff_hour = (
                current_hour
                if current_hour is not None
                else datetime.now(parse_zone(zone_id)).hour
            )
            for hour, rounded, is_cur in parsed_rows:
                # Magicline fills unreached future hours in /today with a 5% placeholder.
                today_bars.append(
                    UtilizationHour(
                        hour=hour,
                        percentage=rounded,
                        is_current=is_cur,
                        observed=(hour <= cutoff_hour),
                    )
                )

        active_checkins: int | None = None
        if isinstance(active_raw, dict):
            if isinstance(active_raw.get("value"), int):
                active_checkins = active_raw["value"]
            elif isinstance(active_raw.get("count"), int):
                active_checkins = active_raw["count"]

        level = self._classify_occupancy_level(
            current_pct=current_pct,
            low_limit=low_limit,
            normal_limit=normal_limit,
            club_open=club_open,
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
            measured_at=datetime.now(UTC) if current_pct is not None else None,
        )

    @staticmethod
    def _extract_bar_hour(row: dict[str, Any], zone_id: str) -> int | None:
        if isinstance(row.get("hour"), int) and 0 <= row["hour"] <= 23:
            return row["hour"]
        raw_st = row.get("startTime")
        if isinstance(raw_st, str):
            parsed_t = parse_hhmm_strict(raw_st)
            if parsed_t is not None:
                return parsed_t.hour
            dt = parse_magicline_datetime(raw_st, zone_id)
            if dt is not None:
                return dt.hour
        return None

    @classmethod
    def _parse_historic_week(
        cls, historic_raw: Any, zone_id: str
    ) -> dict[str, tuple[UtilizationHour, ...]]:
        historic_by_day: dict[str, tuple[UtilizationHour, ...]] = {}
        days_map = (
            historic_raw.get("days")
            if isinstance(historic_raw, dict)
            and isinstance(historic_raw.get("days"), dict)
            else (historic_raw if isinstance(historic_raw, dict) else None)
        )
        if not isinstance(days_map, dict):
            return historic_by_day
        for day_name, entries in days_map.items():
            if not isinstance(entries, list):
                continue
            bars: list[UtilizationHour] = []
            for row in entries:
                if not isinstance(row, dict):
                    continue
                hour = cls._extract_bar_hour(row, zone_id)
                pct = row.get("percentage")
                if hour is not None and isinstance(pct, (int, float)):
                    bars.append(
                        UtilizationHour(
                            hour=hour, percentage=round(pct), is_historic=True
                        )
                    )
            if bars:
                historic_by_day[str(day_name).upper()] = tuple(
                    sorted(bars, key=lambda b: b.hour)
                )
        return historic_by_day

    @staticmethod
    def _classify_occupancy_level(
        *,
        current_pct: int | None,
        low_limit: int | None,
        normal_limit: int | None,
        club_open: bool | None,
    ) -> OccupancyLevel:
        if current_pct is None:
            return (
                OccupancyLevel.CLOSED
                if club_open is False
                else OccupancyLevel.NOT_PUBLISHED
            )
        low_t = low_limit if low_limit is not None else 33
        norm_t = normal_limit if normal_limit is not None else 66
        very_high_t = max(85, norm_t + 15)
        if current_pct >= very_high_t:
            return OccupancyLevel.VERY_HIGH
        if current_pct > norm_t:
            return OccupancyLevel.HIGH
        if current_pct < low_t:
            return OccupancyLevel.LOW
        return OccupancyLevel.NORMAL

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
            try:
                cid = _positive_id(item["id"])
                bid = _consistent_id(item.get("benefitId"))
            except ValueError:
                continue
            name = str(item.get("name") or "Clase").strip()
            desc = (
                str(item["description"]).strip() if item.get("description") else None
            )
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
            wl_active = item.get("waitingListActive") is True
            canceled = bool(
                item.get("canceled") or item.get("appointmentStatus") == "CANCELED"
            )
            pricing = _parse_pricing_info(
                item.get("bookingInfo"),
                booking_option_type=(
                    str(item["benefitBookingOptionType"])
                    if item.get("benefitBookingOptionType")
                    else None
                ),
            )
            for slot in item.get("slots") or []:
                if not isinstance(slot, dict):
                    continue
                st = parse_magicline_datetime(slot.get("startDateTime"), zone_id)
                en = parse_magicline_datetime(slot.get("endDateTime"), zone_id)
                st_studio = slot.get("studio", {})
                if (
                    not st or not en or st.astimezone(UTC) >= en.astimezone(UTC)
                    or not isinstance(st_studio, dict)
                    or slot.get("alreadyBooked", False) is not False
                    or slot.get("onWaitingList", False) is not False
                ):
                    continue
                try:
                    _consistent_id(studio_id, st_studio.get("id"), slot.get("studioId"))
                    _consistent_id(cid, slot.get("courseAppointmentId"))
                    _consistent_id(bid, slot.get("benefitId"))
                except ValueError:
                    continue
                sessions.append(
                    CourseSession(
                        course_id=cid,
                        benefit_id=bid,
                        name=name,
                        start=st,
                        end=en,
                        studio_id=studio_id,
                        studio_name=str(st_studio.get("name") or f"Club {studio_id}"),
                        description=desc,
                        booked_participants=booked,
                        max_participants=max_p,
                        waiting_list_active=wl_active,
                        canceled=canceled,
                        bookable=slot.get("bookable") is True and not canceled,
                        pricing=pricing,
                    )
                )
        return sorted(sessions, key=lambda c: (c.start, c.course_id))

    # ------------------------------------------------------------------
    # Member bookings ("Mis reservas") & authorized writes
    # ------------------------------------------------------------------

    async def async_get_bookings_detailed(
        self,
        *,
        limit: int = 100,
        zone_id: str = DEFAULT_TIMEZONE,
        include_canceled: bool = False,
    ) -> BookingsFetchResult:
        """Fetch member bookings returning immutable completeness & raw ID evidence.

        Never drops raw IDs when a record is missing required fields (e.g. endDateTime),
        never uses shared mutable flags across concurrent callers, and marks the result
        incomplete if any record is malformed or pagination indicates truncation.
        """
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

        truncated = False
        raw_items: Any = data
        if isinstance(data, dict):
            # Handle paginated envelopes gracefully and detect truncation
            for list_key in ("content", "items", "data", "results"):
                if isinstance(data.get(list_key), list):
                    raw_items = data[list_key]
                    break
            else:
                raise PlanetFitnessUnexpectedResponseError(
                    "Bookings payload dict does not contain a recognizable list"
                )
            if (
                data.get("last") is False
                or data.get("hasNext") is True
                or data.get("hasMore") is True
                or data.get("nextPage") is not None
                or data.get("nextCursor") is not None
                or data.get("nextToken") is not None
                or (
                    isinstance(data.get("totalElements"), int)
                    and data["totalElements"] > len(raw_items)
                )
            ):
                truncated = True
        elif not isinstance(data, list):
            raise PlanetFitnessUnexpectedResponseError("Bookings payload is not a list")

        if len(raw_items) >= limit:
            truncated = True

        self.last_bookings_truncated = truncated
        bookings: list[MemberBooking] = []
        raw_booking_ids: set[str] = set()
        raw_numeric_ids: set[int] = set()
        skipped_records = 0

        for item in raw_items:
            if not isinstance(item, dict):
                skipped_records += 1
                continue

            # Always preserve every raw identifier (lowercased) BEFORE validating fields
            for str_key in ("uuid", "bookingId", "calendarItemId", "id"):
                val = item.get(str_key)
                if val is not None and not isinstance(val, bool) and str(val).strip():
                    raw_booking_ids.add(str(val).strip().lower())

            for id_key in ("id", "calendarItemId", "bookingId"):
                with contextlib.suppress(ValueError):
                    raw_numeric_ids.add(_positive_id(item.get(id_key)))
            raw_uuid_val = item.get("uuid")
            if isinstance(raw_uuid_val, str) and ":" in raw_uuid_val:
                uuid_parts = raw_uuid_val.split(":")
                if (
                    len(uuid_parts) == 2
                    and uuid_parts[1].isascii()
                    and uuid_parts[1].isdecimal()
                ):
                    with contextlib.suppress(ValueError):
                        raw_numeric_ids.add(_positive_id(uuid_parts[1]))

            item_type = item.get("itemType")
            if item_type == "WORKOUT":
                continue

            start = parse_magicline_datetime(item.get("startDateTime"), zone_id)
            end = parse_magicline_datetime(item.get("endDateTime"), zone_id)
            if (
                not start
                or not end
                or start.astimezone(UTC) >= end.astimezone(UTC)
                or not isinstance(item_type, str)
                or not item_type.strip()
                or (
                    item.get("onWaitingList") is not None
                    and not isinstance(item.get("onWaitingList"), bool)
                )
                or any(
                    item.get(key) is not None
                    and (not isinstance(item[key], str) or not item[key].strip())
                    for key in (
                        "status",
                        "customerStatus",
                        "participantStatus",
                        "calendarItemStatus",
                    )
                )
            ):
                # Incomplete/malformed reservation record: never treat as vanished!
                skipped_records += 1
                continue

            # Never coerce a missing status into BOOKED; detect conflicts across all status fields
            cs_raw = (
                item["customerStatus"].strip()
                if isinstance(item.get("customerStatus"), str)
                and item["customerStatus"].strip()
                else None
            )
            st_raw = (
                item["status"].strip()
                if isinstance(item.get("status"), str) and item["status"].strip()
                else None
            )
            ps_upper = (
                item["participantStatus"].strip().upper()
                if isinstance(item.get("participantStatus"), str)
                and item["participantStatus"].strip()
                else None
            )
            cis_upper = (
                item["calendarItemStatus"].strip().upper()
                if isinstance(item.get("calendarItemStatus"), str)
                and item["calendarItemStatus"].strip()
                else None
            )
            on_wl = item.get("onWaitingList")
            cs_parsed = parse_booking_status(cs_raw) if cs_raw else None
            st_parsed = parse_booking_status(st_raw) if st_raw else None
            if cs_raw and st_raw and cs_parsed != st_parsed:
                # Contradictory statuses (e.g. BOOKED vs CANCELED/UNKNOWN): mark incomplete, preserve raw IDs
                skipped_records += 1
                continue

            canceled_aux = ps_upper in (
                "CANCELED",
                "CANCELLED",
                "DECLINED",
                "REJECTED",
                "NO_SHOW_CANCELED",
            ) or cis_upper in ("CANCELED", "CANCELLED")
            explicit_parsed = cs_parsed if cs_raw is not None else st_parsed
            if explicit_parsed is not None:
                if (
                    (explicit_parsed == BookingStatus.BOOKED and on_wl is True)
                    or (
                        explicit_parsed == BookingStatus.WAITING_LIST
                        and on_wl is False
                    )
                    or (
                        explicit_parsed
                        in (
                            BookingStatus.BOOKED,
                            BookingStatus.WAITING_LIST,
                            BookingStatus.PENDING,
                        )
                        and canceled_aux
                    )
                    or (
                        explicit_parsed == BookingStatus.CANCELED
                        and (
                            ps_upper in ("BOOKED", "CONFIRMED")
                            or cis_upper in ("BOOKED", "CONFIRMED")
                        )
                    )
                ):
                    skipped_records += 1
                    continue
                if (
                    cs_parsed == BookingStatus.CANCELED
                    or st_parsed == BookingStatus.CANCELED
                ):
                    raw_status = (
                        cs_raw
                        if cs_parsed == BookingStatus.CANCELED
                        else (st_raw or "CANCELED")
                    )
                    booking_status = BookingStatus.CANCELED
                elif cs_raw is not None:
                    raw_status = cs_raw
                    booking_status = cs_parsed or BookingStatus.UNKNOWN
                else:
                    raw_status = st_raw or "UNKNOWN"
                    booking_status = st_parsed or BookingStatus.UNKNOWN
            elif canceled_aux:
                if ps_upper in ("BOOKED", "CONFIRMED") or cis_upper in (
                    "BOOKED",
                    "CONFIRMED",
                ):
                    skipped_records += 1
                    continue
                raw_status = "CANCELED"
                booking_status = BookingStatus.CANCELED
            elif on_wl is True:
                if ps_upper in ("BOOKED", "CONFIRMED"):
                    skipped_records += 1
                    continue
                raw_status = "WAITING_LIST"
                booking_status = BookingStatus.WAITING_LIST
            elif (
                on_wl is False
                and ps_upper in ("UNSET", "BOOKED", "CONFIRMED", "PLANNED")
                and (
                    cis_upper is None
                    or cis_upper in ("PLANNED", "SCHEDULED", "BOOKED", "CONFIRMED")
                )
            ):
                raw_status = "BOOKED"
                booking_status = BookingStatus.BOOKED
            elif on_wl is False and ps_upper in (
                "PENDING",
                "REQUESTED",
                "RESERVED_PENDING",
            ):
                raw_status = "PENDING"
                booking_status = BookingStatus.PENDING
            else:
                raw_status = "UNKNOWN"
                booking_status = BookingStatus.UNKNOWN

            studio = item.get("studio", {})
            benefit = item.get("benefit", {})
            if not isinstance(studio, dict) or not isinstance(benefit, dict):
                skipped_records += 1
                continue
            try:
                booking_id, numeric_id = _booking_identifiers(item)
                studio_id = _consistent_id(studio.get("id"), item.get("studioId"))
                raw_benefit = _consistent_id(item.get("benefitId"), benefit.get("id"))
                raw_course = _consistent_id(item.get("courseAppointmentId"), item.get("courseId"))
                resource_ids = _extract_resource_ids(item)
            except ValueError:
                skipped_records += 1
                continue

            cancelable_val: bool | None = (
                bool(item["cancelable"])
                if isinstance(item.get("cancelable"), bool)
                else None
            )
            if (
                raw_benefit is None
                and raw_course is None
                and numeric_id is not None
                and item_type.strip().upper() in ("SINGLE", "SINGLE_APPOINTMENT")
            ):
                detail = await self._async_get_calendar_item_detail(numeric_id)
                if detail is not None:
                    detail_studio = detail.get("studio", {})
                    detail_benefit = detail.get("benefit", {})
                    if not isinstance(detail_studio, dict) or not isinstance(
                        detail_benefit, dict
                    ):
                        skipped_records += 1
                        continue
                    try:
                        studio_id = _consistent_id(
                            studio_id,
                            detail.get("studioId"),
                            detail_studio.get("id"),
                        )
                        raw_benefit = _consistent_id(
                            raw_benefit,
                            detail.get("benefitId"),
                            detail_benefit.get("id"),
                        )
                    except ValueError:
                        skipped_records += 1
                        continue
                    if cancelable_val is None and isinstance(
                        detail.get("cancelable"), bool
                    ):
                        cancelable_val = bool(detail["cancelable"])
                    raw_dcis = detail.get("calendarItemStatus")
                    if raw_dcis is not None:
                        if not isinstance(raw_dcis, str) or not raw_dcis.strip():
                            skipped_records += 1
                            continue
                        dcis_upper = raw_dcis.strip().upper()
                        if dcis_upper in ("CANCELED", "CANCELLED"):
                            if explicit_parsed is not None and explicit_parsed != BookingStatus.CANCELED:
                                skipped_records += 1
                                continue
                            raw_status = "CANCELED"
                            booking_status = BookingStatus.CANCELED
                        elif (
                            explicit_parsed is None
                            and booking_status == BookingStatus.BOOKED
                            and dcis_upper
                            not in ("PLANNED", "SCHEDULED", "BOOKED", "CONFIRMED")
                        ):
                            raw_status = dcis_upper
                            booking_status = BookingStatus.UNKNOWN

            if not include_canceled and booking_status == BookingStatus.CANCELED:
                continue

            bookings.append(
                MemberBooking(
                    booking_id=booking_id,
                    numeric_id=numeric_id,
                    title=str(
                        item.get("title") or item.get("name") or "Reserva"
                    ).strip(),
                    item_type=item_type,
                    start=start,
                    end=end,
                    studio_id=studio_id,
                    studio_name=str(studio["name"]) if studio.get("name") else None,
                    benefit_id=raw_benefit,
                    course_id=raw_course,
                    resource_ids=resource_ids,
                    status=raw_status,
                    booking_status=booking_status,
                    cancelable=cancelable_val,
                )
            )
        ordered = tuple(sorted(bookings, key=lambda b: (b.start, b.booking_id)))
        return BookingsFetchResult(
            bookings=ordered,
            raw_booking_ids=frozenset(raw_booking_ids),
            raw_numeric_ids=frozenset(raw_numeric_ids),
            skipped_records=skipped_records,
            truncated=truncated,
        )

    async def _async_get_calendar_item_detail(
        self, numeric_id: int
    ) -> dict[str, Any] | None:
        """Fetch and cache /nox/v1/calendar/{id} metadata (benefitId, cancelable, calendarItemStatus)."""
        now = datetime.now(UTC)
        cached = self._booking_detail_cache.get(numeric_id)
        if cached is not None and (now - cached[0]) < timedelta(minutes=30):
            return cached[1]
        try:
            detail = await self._request_json(
                "GET",
                f"/nox/v1/calendar/{numeric_id}",
                require_auth=True,
                allow_404=True,
            )
        except PlanetFitnessError:
            return None
        if not isinstance(detail, dict) or not detail:
            return None
        if detail.get("id") is not None:
            try:
                if _positive_id(detail.get("id")) != numeric_id:
                    return None
            except ValueError:
                return None
        if len(self._booking_detail_cache) >= 256:
            self._booking_detail_cache.pop(next(iter(self._booking_detail_cache)), None)
        self._booking_detail_cache[numeric_id] = (now, detail)
        return detail

    async def async_get_bookings(
        self,
        *,
        limit: int = 100,
        zone_id: str = DEFAULT_TIMEZONE,
        include_canceled: bool = False,
    ) -> list[MemberBooking]:
        """Fetch upcoming member reservations from Mis reservas (list wrapper)."""
        res = await self.async_get_bookings_detailed(
            limit=limit, zone_id=zone_id, include_canceled=include_canceled
        )
        return list(res.bookings)

    async def async_get_cancellation_rule(
        self, calendar_item_id: int, zone_id: str = DEFAULT_TIMEZONE
    ) -> CancellationRule:
        """Strictly fail-closed cancellation policy evaluator using an explicit allowlist.

        Absence of a prohibition never grants permission:
        - Missing cancelationType -> INCOMPLETE_INFO (blocked)
        - Unrecognized cancelationType -> UNKNOWN_POLICY (blocked)
        - Fee/penalty policy without exact Decimal amount AND valid ISO currency -> INCOMPLETE_INFO (blocked)
        - Deadline passed (flag or wall-clock comparison) -> DEADLINE_EXPIRED (blocked)
        """
        try:
            data = await self._request_json(
                "GET",
                f"/nox/v1/calendar/{calendar_item_id}/cancelationruleinfo",
                require_auth=True,
                allow_404=True,
            )
        except PlanetFitnessError:
            return CancellationRule(
                status=CancellationPolicyStatus.COMMUNICATION_ERROR,
                can_cancel=False,
                reason="communication_error",
            )

        if not isinstance(data, dict) or not data:
            return CancellationRule(
                status=CancellationPolicyStatus.UNKNOWN_POLICY,
                can_cancel=False,
                reason="empty_or_invalid_policy_payload",
            )

        cancel_type = (
            data["cancelationType"].strip().upper()
            if isinstance(data.get("cancelationType"), str)
            and data["cancelationType"].strip()
            else None
        )
        after_deadline = data.get("afterLastPossibleCancelationDate")
        raw_last_possible = data.get("lastPossibleCancelationDate")
        last_possible = parse_magicline_datetime(raw_last_possible, zone_id)

        # Fail closed on malformed/unparseable deadline fields
        if after_deadline is not None and not isinstance(after_deadline, bool):
            return CancellationRule(
                status=CancellationPolicyStatus.INCOMPLETE_INFO,
                can_cancel=False,
                cancelation_type=cancel_type,
                reason="invalid_after_deadline_flag",
            )
        if raw_last_possible is not None and last_possible is None:
            return CancellationRule(
                status=CancellationPolicyStatus.INCOMPLETE_INFO,
                can_cancel=False,
                cancelation_type=cancel_type,
                reason="unparseable_deadline_datetime",
            )

        # 1. Missing cancelationType is always incomplete (even if afterLastPossibleCancelationDate=False)
        if cancel_type is None:
            return CancellationRule(
                status=CancellationPolicyStatus.INCOMPLETE_INFO,
                can_cancel=False,
                last_possible_cancelation=last_possible,
                reason="missing_cancelation_type",
            )

        # 2. Explicit forbidden policies
        if cancel_type in _FORBIDDEN_CANCELATION_TYPES:
            return CancellationRule(
                status=CancellationPolicyStatus.FORBIDDEN,
                can_cancel=False,
                cancelation_type=cancel_type,
                last_possible_cancelation=last_possible,
                reason="policy_forbidden",
            )

        # 3. Allowlist check: any unknown/new policy string is blocked fail-closed
        if cancel_type not in _KNOWN_CANCELATION_TYPES:
            return CancellationRule(
                status=CancellationPolicyStatus.UNKNOWN_POLICY,
                can_cancel=False,
                cancelation_type=cancel_type,
                last_possible_cancelation=last_possible,
                reason=f"unrecognized_policy:{cancel_type}",
            )

        # 4. Deadline checks (explicit boolean flag AND real wall-clock deadline, inclusive fail-closed)
        now_local = datetime.now(parse_zone(zone_id))
        if after_deadline is True or (
            last_possible is not None and now_local >= last_possible
        ):
            return CancellationRule(
                status=CancellationPolicyStatus.DEADLINE_EXPIRED,
                can_cancel=False,
                has_penalty=(cancel_type in _PENALTY_CANCELATION_TYPES),
                cancelation_type=cancel_type,
                last_possible_cancelation=last_possible,
                reason="deadline_expired",
            )

        if (
            cancel_type == "CANCELATION_AFTER_LATEST_NOT_POSSIBLE"
            and not isinstance(after_deadline, bool)
            and last_possible is None
        ):
            return CancellationRule(
                status=CancellationPolicyStatus.INCOMPLETE_INFO,
                can_cancel=False,
                cancelation_type=cancel_type,
                reason="missing_deadline_status",
            )

        # 5. Inspect ALL penalty fields (never break early so conflicting fees cannot hide)
        penalty_field_present = False
        parsed_penalties: list[tuple[Decimal | None, str | None]] = []
        for key in ("penalty", "cancelationFee", "fee", "noShowPenalty", "feeAmount"):
            if key not in data or data[key] is None:
                continue
            raw_pen = data[key]
            if isinstance(raw_pen, bool):
                if raw_pen:
                    penalty_field_present = True
                continue
            penalty_field_present = True
            if isinstance(raw_pen, dict):
                p_amt, p_cur, _ = _extract_money_pair(raw_pen)
            else:
                p_amt = parse_decimal_amount(raw_pen)
                p_cur = parse_currency(
                    data.get("currency") or data.get("penaltyCurrency")
                )
            parsed_penalties.append((p_amt, p_cur))

        penalty_amount: Decimal | None = None
        penalty_currency: str | None = None
        if parsed_penalties:
            unique_penalties = set(parsed_penalties)
            if len(unique_penalties) > 1:
                return CancellationRule(
                    status=CancellationPolicyStatus.INCOMPLETE_INFO,
                    can_cancel=False,
                    has_penalty=True,
                    cancelation_type=cancel_type,
                    last_possible_cancelation=last_possible,
                    reason="conflicting_penalty_fields",
                )
            penalty_amount, penalty_currency = parsed_penalties[0]

        implies_penalty = (
            cancel_type in _PENALTY_CANCELATION_TYPES
            or penalty_field_present
            or "FEE" in cancel_type
            or "PENALTY" in cancel_type
        )

        if implies_penalty:
            # Penalty policy with missing/invalid amount or unknown currency MUST fail closed
            if (
                penalty_amount is None
                or penalty_currency is None
                or penalty_amount <= Decimal(0)
            ):
                return CancellationRule(
                    status=CancellationPolicyStatus.INCOMPLETE_INFO,
                    can_cancel=False,
                    has_penalty=True,
                    penalty_amount=penalty_amount,
                    penalty_currency=penalty_currency,
                    cancelation_type=cancel_type,
                    last_possible_cancelation=last_possible,
                    reason="unknown_penalty_amount_or_currency",
                )
            return CancellationRule(
                status=CancellationPolicyStatus.ALLOWED_WITH_PENALTY,
                can_cancel=True,
                has_penalty=True,
                penalty_amount=penalty_amount,
                penalty_currency=penalty_currency,
                cancelation_type=cancel_type,
                last_possible_cancelation=last_possible,
            )

        # 6. Explicitly allowlisted penalty-free policy before deadline
        return CancellationRule(
            status=CancellationPolicyStatus.ALLOWED,
            can_cancel=True,
            has_penalty=False,
            cancelation_type=cancel_type,
            last_possible_cancelation=last_possible,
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
                visits_this_week=0,
                visits_30_days=0,
                visits_year=0,
                current_week_streak=0,
                last_visit_date=None,
                days_since_last_visit=None,
                checked_at=datetime.now(UTC),
            )

        visit_dates: list[date] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            d = parse_magicline_date(row.get("date")) or parse_magicline_date(
                row.get("checkinTime")
            )
            if d:
                visit_dates.append(d)

        this_iso_week = today.isocalendar()[:2]
        cutoff_30 = today - timedelta(days=30)
        visits_week = sum(1 for d in visit_dates if d.isocalendar()[:2] == this_iso_week)
        visits_30 = sum(1 for d in visit_dates if d >= cutoff_30)
        visits_year = sum(1 for d in visit_dates if d.year == today.year)
        last_visit = max(visit_dates) if visit_dates else None
        days_since = (today - last_visit).days if last_visit is not None else None

        visited_weeks = {d.isocalendar()[:2] for d in visit_dates}
        streak = 0
        cursor_day = today
        if cursor_day.isocalendar()[:2] not in visited_weeks:
            cursor_day -= timedelta(days=7)
        while cursor_day.isocalendar()[:2] in visited_weeks:
            streak += 1
            cursor_day -= timedelta(days=7)

        return AttendanceSummary(
            visits_this_week=visits_week,
            visits_30_days=visits_30,
            visits_year=visits_year,
            current_week_streak=streak,
            last_visit_date=last_visit,
            days_since_last_visit=days_since,
            checked_at=datetime.now(UTC),
        )
