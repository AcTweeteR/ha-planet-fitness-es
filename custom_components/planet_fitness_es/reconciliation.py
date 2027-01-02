"""Shared evidence rules for live writes and read-only recovery."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from homeassistant.exceptions import ServiceValidationError

from .models import (
    BookingOutcome,
    BookingsFetchResult,
    BookingStatus,
    CostClassification,
    MemberBooking,
    PricingInfo,
    format_decimal_amount,
    normalize_text,
    parse_booking_status,
    parse_currency,
    parse_decimal_amount,
)


@dataclass(frozen=True)
class BookingMatchResult:
    """Only a unique complete candidate can expose a booking."""

    status: Literal["matched", "none", "ambiguous", "contradictory"]
    booking: MemberBooking | None = None
    matches: tuple[MemberBooking, ...] = ()


def validate_acknowledged_price(
    raw_cost: object,
    raw_currency: object,
    pricing: PricingInfo,
    *,
    acknowledged_contingent: bool = False,
) -> tuple[Decimal, str | None]:
    """Check exact monetary and benefit terms independently of global permissions."""
    amount = parse_decimal_amount(raw_cost)
    if amount is None:
        raise ServiceValidationError(
            "acknowledged_cost must be a finite non-negative monetary amount"
        )
    currency = parse_currency(raw_currency)
    if raw_currency is not None and currency is None:
        raise ServiceValidationError(
            "acknowledged_currency must be a valid supported 3-letter ISO currency code"
        )
    if pricing.classification == CostClassification.NOT_AVAILABLE:
        raise ServiceValidationError("Service is not available for booking")
    if pricing.consumes_contingent and acknowledged_contingent is not True:
        raise ServiceValidationError(
            "Service consumes a limited contingent/voucher; set acknowledged_contingent=true to confirm"
        )
    if not pricing.is_bookable_cost_known or pricing.amount is None:
        raise ServiceValidationError("Provider price is unknown or incomplete")
    if amount != pricing.amount:
        cur_label = f" {pricing.currency}" if pricing.currency else ""
        raise ServiceValidationError(
            f"acknowledged_cost mismatch: expected {format_decimal_amount(pricing.amount)}{cur_label}"
        )
    if pricing.currency is not None and currency != pricing.currency:
        raise ServiceValidationError(
            f"acknowledged_currency mismatch: expected '{pricing.currency}'"
        )
    return amount, pricing.currency


def extract_provider_booking_id(result: Any) -> str | None:
    """A malformed provider identifier cannot silently enable fallback by time."""
    if not isinstance(result, dict):
        return None
    for key in ("uuid", "bookingId", "calendarItemId", "id"):
        value = result.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, str | int):
                raise ValueError("Invalid booking identifier")
            identifier = str(value).strip()
            if not identifier or (identifier.isdigit() and int(identifier) <= 0):
                raise ValueError("Invalid booking identifier")
            return identifier
    return None


def _ids_comparable_and_contradictory(expected_id: str, booking: MemberBooking) -> bool:
    return expected_id not in (booking.booking_id, str(booking.numeric_id) if booking.numeric_id else None)


_COURSE_TYPES = {"course", "course_appointment", "class", "group_course"}
_APPOINTMENT_TYPES = {
    "single",
    "appointment",
    "single_appointment",
    "benefit",
    "single_appointment_benefit",
}


def _item_types_compatible(booking_type: str, expected_type: str) -> bool:
    actual, expected = normalize_text(booking_type), normalize_text(expected_type)
    return any({actual, expected} <= aliases for aliases in (_COURSE_TYPES, _APPOINTMENT_TYPES))


def _valid_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _instant(value: datetime | None) -> datetime | None:
    # datetime equality can treat the two folds of a repeated hour as identical.
    if value is None or value.tzinfo is None:
        return None
    return value.astimezone(UTC)


def find_matching_booking(
    bookings: Sequence[MemberBooking],
    *,
    booking_id: str | None = None,
    studio_id: int | None = None,
    benefit_id: int | None = None,
    course_id: int | None = None,
    item_type: str | None = None,
    title: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    resource_ids: Sequence[int] | None = None,
    include_canceled: bool = False,
    exclude_booking_ids: set[str] | None = None,
    complete: bool = True,
) -> BookingMatchResult:
    """Match the whole operation, requiring an explicit ID match if supplied."""
    if not complete:
        return BookingMatchResult("ambiguous")
    excluded = exclude_booking_ids or set()
    begin, finish = _instant(start), _instant(end)
    course = normalize_text(item_type) in _COURSE_TYPES
    expected_title = normalize_text(title)
    candidates: list[MemberBooking] = []
    for booking in bookings:
        id_match = booking_id is not None and not _ids_comparable_and_contradictory(booking_id, booking)
        if (
            booking.booking_id in excluded
            or (booking.numeric_id is not None and str(booking.numeric_id) in excluded)
            or (not include_canceled and booking.booking_status == BookingStatus.CANCELED)
        ):
            if id_match:
                return BookingMatchResult("contradictory", matches=(booking,))
            continue
        if (
            _instant(booking.start) != begin
            or _instant(booking.end) != finish
            or (studio_id is not None and booking.studio_id is not None and booking.studio_id != studio_id)
            or (benefit_id is not None and booking.benefit_id is not None and booking.benefit_id != benefit_id)
            or (course_id is not None and booking.course_id is not None and booking.course_id != course_id)
            or (item_type and booking.item_type and not _item_types_compatible(booking.item_type, item_type))
        ):
            if id_match:
                return BookingMatchResult("contradictory", matches=(booking,))
            continue
        candidates.append(booking)
    if not candidates:
        return BookingMatchResult("none")
    if len(candidates) != 1:
        return BookingMatchResult("ambiguous", matches=tuple(candidates))
    candidate = candidates[0]
    if (
        (booking_id is not None and _ids_comparable_and_contradictory(booking_id, candidate))
        or (expected_title and candidate.title and normalize_text(candidate.title) != expected_title)
        or (not course and candidate.course_id is not None)
        or (resource_ids is not None and sorted(candidate.resource_ids) != sorted(resource_ids))
    ):
        return BookingMatchResult("contradictory", matches=(candidate,))
    if (
        begin is None or finish is None or begin >= finish
        or not _valid_id(studio_id) or candidate.studio_id != studio_id
        or not _valid_id(course_id if course else benefit_id)
        or (benefit_id is not None and candidate.benefit_id != benefit_id)
        or (course and candidate.course_id != course_id)
        or not item_type or not _item_types_compatible(candidate.item_type, item_type)
        or not candidate.booking_id.strip() or (expected_title and not candidate.title)
        or (not course and resource_ids is None)
        or not all(_valid_id(value) for value in candidate.resource_ids)
    ):
        return BookingMatchResult("ambiguous", matches=(candidate,))
    return BookingMatchResult("matched", booking=candidate, matches=(candidate,))


def outcome_from_booking(
    booking: MemberBooking, *, already_exists: bool = False
) -> tuple[BookingOutcome, bool]:
    """Only explicit confirmation in Mis reservas counts as booked."""
    status = booking.booking_status
    if status == BookingStatus.WAITING_LIST:
        return BookingOutcome.WAITING_LIST, False
    if status == BookingStatus.PENDING:
        return BookingOutcome.PENDING, False
    if status == BookingStatus.CANCELED:
        return BookingOutcome.REJECTED, False
    if status != BookingStatus.BOOKED or parse_booking_status(booking.status) != BookingStatus.BOOKED:
        return BookingOutcome.UNKNOWN_RESULT, False
    return (BookingOutcome.ALREADY_EXISTS if already_exists else BookingOutcome.CONFIRMED), True


def reconcile_pending(
    fetch: BookingsFetchResult,
    pending: dict[str, Any],
    *,
    entry_id: str,
    account_hash: str | None,
) -> tuple[BookingOutcome, MemberBooking | None]:
    """Reconstruct evidence without filling gaps in legacy or damaged records."""
    unknown = (BookingOutcome.UNKNOWN_RESULT, None)
    if (
        not isinstance(pending, dict)
        or not account_hash or account_hash != pending.get("account_hash")
        or not entry_id or entry_id != pending.get("entry_id")
        or not fetch.complete
    ):
        return unknown
    try:
        resources = pending["resource_ids"]
        existing = pending["exclude_booking_ids"]
        if (
            not isinstance(resources, list) or not all(_valid_id(i) for i in resources)
            or not isinstance(existing, list) or not all(isinstance(i, str) and i for i in existing)
            or not isinstance(pending["item_type"], str)
            or not isinstance(pending.get("title", ""), str)
            or (pending.get("booking_id") is not None and not isinstance(pending["booking_id"], str))
        ):
            return unknown
        result = find_matching_booking(
            fetch.bookings,
            booking_id=pending.get("booking_id"),
            studio_id=pending["studio_id"],
            benefit_id=pending["benefit_id"],
            course_id=pending.get("course_id"),
            item_type=pending["item_type"],
            title=pending.get("title"),
            start=datetime.fromisoformat(pending["start"]),
            end=datetime.fromisoformat(pending["end"]),
            resource_ids=None if normalize_text(pending["item_type"]) in _COURSE_TYPES else resources,
            exclude_booking_ids=set(existing),
        )
    except (KeyError, ValueError, TypeError, OverflowError):
        return unknown
    if result.booking is None:
        return unknown
    return outcome_from_booking(result.booking)[0], result.booking
