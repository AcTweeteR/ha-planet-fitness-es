"""Shared fixtures and synthetic payloads for Planet Fitness España tests."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.planet_fitness_es.models import (
    AppointmentSlot,
    AttendanceSummary,
    BenefitAvailability,
    BenefitSummary,
    BookingStatus,
    CancellationPolicyStatus,
    CancellationRule,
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
    build_portal_url,
    parse_zone,
)

DEMO_STUDIO_ID = 100001
DEMO_STUDIO_NAME = "Club Demo, Madrid"
DEMO_STUDIO_2_ID = 100002
DEMO_STUDIO_2_NAME = "Club Norte, Valencia"
DEMO_BENEFIT_MEN_ID = 200001
DEMO_BENEFIT_WOMEN_ID = 200002


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable loading custom_components in Home Assistant tests."""


def make_slot(
    *,
    studio_id: int = DEMO_STUDIO_ID,
    benefit_id: int = DEMO_BENEFIT_MEN_ID,
    hours_from_now: int = 24,
    resource_ids: tuple[int, ...] = (501,),
    bookable: bool = True,
) -> AppointmentSlot:
    tz = parse_zone("Europe/Madrid")
    start = (datetime.now(tz) + timedelta(hours=hours_from_now)).replace(
        minute=0, second=0, microsecond=0
    )
    end = start + timedelta(minutes=20)
    return AppointmentSlot(
        studio_id=studio_id,
        benefit_id=benefit_id,
        start=start,
        end=end,
        raw_start=f"{start.isoformat()}[Europe/Madrid]",
        raw_end=f"{end.isoformat()}[Europe/Madrid]",
        resource_ids=resource_ids,
        resource_label="Estilista Demo",
        bookable=bookable,
    )


def make_studio_detail(
    studio_id: int = DEMO_STUDIO_ID, name: str = DEMO_STUDIO_NAME
) -> StudioDetail:
    return StudioDetail(
        studio_id=studio_id,
        name=name,
        zone_id="Europe/Madrid",
        opening_hours=(
            OpeningHourEntry("MONDAY", "FRIDAY", "06:00:00", "00:00:00"),
            OpeningHourEntry("SATURDAY", "SUNDAY", "08:00:00", "20:00:00"),
        ),
        closing_periods=(),
    )


def make_occupancy(revealed: bool = False) -> ClubOccupancy:
    if not revealed:
        return ClubOccupancy(revealed=False, level=OccupancyLevel.NOT_PUBLISHED)
    return ClubOccupancy(
        revealed=True,
        current_percentage=42,
        level=OccupancyLevel.NORMAL,
        active_checkins=None,
        low_limit=30,
        normal_limit=70,
        today_hourly=(
            UtilizationHour(hour=10, percentage=35, is_current=False),
            UtilizationHour(hour=11, percentage=42, is_current=True),
        ),
        historic_weekday_hourly={
            "MONDAY": (
                UtilizationHour(hour=10, percentage=30, is_historic=True),
                UtilizationHour(hour=11, percentage=45, is_historic=True),
                UtilizationHour(hour=12, percentage=25, is_historic=True),
                UtilizationHour(hour=13, percentage=20, is_historic=True),
            )
        },
    )


def make_availability(
    *,
    studio_id: int = DEMO_STUDIO_ID,
    benefit_id: int = DEMO_BENEFIT_MEN_ID,
    benefit_name: str = "PF Cuts Hombre",
    slots: tuple[AppointmentSlot, ...] | None = None,
    status: SlotAvailabilityStatus | None = None,
    usable: bool | None = True,
    cost_amount: float | None = 0.0,
    pricing: PricingInfo | None = None,
) -> BenefitAvailability:
    actual_slots = (
        slots
        if slots is not None
        else (make_slot(studio_id=studio_id, benefit_id=benefit_id),)
    )
    actual_status = (
        status
        if status is not None
        else (
            SlotAvailabilityStatus.AVAILABLE
            if actual_slots
            else SlotAvailabilityStatus.AGENDA_NOT_PUBLISHED
        )
    )
    if pricing is None:
        if cost_amount is None:
            pricing = PricingInfo(classification=CostClassification.UNKNOWN)
        else:
            dec = Decimal(str(cost_amount)).quantize(Decimal("0.01"))
            pricing = PricingInfo(
                classification=(
                    CostClassification.INCLUDED_IN_MEMBERSHIP
                    if dec == Decimal(0)
                    else CostClassification.PAID
                ),
                amount=dec,
                currency=None if dec == Decimal(0) else "EUR",
            )
    return BenefitAvailability(
        studio_id=studio_id,
        benefit_id=benefit_id,
        benefit_name=benefit_name,
        duration_minutes=20,
        status=actual_status,
        slots=actual_slots,
        next_available_slot=actual_slots[0] if actual_slots else None,
        horizon_days=14,
        booking_url=build_portal_url(f"/appointment/{benefit_id}"),
        usable=usable,
        pricing=pricing,
        checked_at=datetime.now(UTC),
    )


def make_course(
    studio_id: int = DEMO_STUDIO_ID,
    studio_name: str = DEMO_STUDIO_NAME,
    *,
    course_id: int = 300001,
    name: str = "CORE",
    booked_participants: int = 8,
    max_participants: int = 12,
    waiting_list_active: bool = False,
    canceled: bool = False,
    pricing: PricingInfo | None = None,
) -> CourseSession:
    tz = parse_zone("Europe/Madrid")
    start = (datetime.now(tz) + timedelta(hours=3)).replace(
        minute=0, second=0, microsecond=0
    )
    return CourseSession(
        course_id=course_id,
        benefit_id=300010,
        name=name,
        start=start,
        end=start + timedelta(minutes=30),
        studio_id=studio_id,
        studio_name=studio_name,
        description="Entrenamiento de core",
        booked_participants=booked_participants,
        max_participants=max_participants,
        waiting_list_active=waiting_list_active,
        canceled=canceled,
        bookable=not canceled,
        pricing=pricing
        or PricingInfo(
            classification=CostClassification.INCLUDED_IN_MEMBERSHIP,
            amount=Decimal("0.00"),
            currency=None,
        ),
    )


def make_booking(
    *,
    booking_id: str = "bk-demo-1",
    numeric_id: int | None = 9001,
    title: str = "PF Cuts Hombre",
    item_type: str = "APPOINTMENT",
    start: datetime | None = None,
    end: datetime | None = None,
    studio_id: int | None = DEMO_STUDIO_ID,
    studio_name: str | None = DEMO_STUDIO_NAME,
    benefit_id: int | None = DEMO_BENEFIT_MEN_ID,
    course_id: int | None = None,
    resource_ids: tuple[int, ...] = (501,),
    status: str = "BOOKED",
    booking_status: BookingStatus = BookingStatus.BOOKED,
    cancelable: bool | None = True,
) -> MemberBooking:
    tz = parse_zone("Europe/Madrid")
    st = start or (datetime.now(tz) + timedelta(days=2)).replace(
        minute=0, second=0, microsecond=0
    )
    en = end or (st + timedelta(minutes=20))
    return MemberBooking(
        booking_id=booking_id,
        numeric_id=numeric_id,
        title=title,
        item_type=item_type,
        start=st,
        end=en,
        studio_id=studio_id,
        studio_name=studio_name,
        benefit_id=benefit_id,
        course_id=course_id,
        resource_ids=resource_ids,
        status=status,
        booking_status=booking_status,
        cancelable=cancelable,
    )


def build_mock_client(
    *,
    member_mode: bool = False,
    studio_id: int = DEMO_STUDIO_ID,
    studio_name: str = DEMO_STUDIO_NAME,
    slots: tuple[AppointmentSlot, ...] | None = None,
    bookings: list[MemberBooking] | None = None,
    occupancy_revealed: bool = False,
) -> MagicMock:
    """Create a synthetic async PlanetFitnessClient mock."""
    client = MagicMock()
    client.is_member_mode = member_mode
    client.request_count = 4
    client.async_close = AsyncMock(return_value=None)
    client.async_get_studios = AsyncMock(
        return_value=[
            StudioSummary(DEMO_STUDIO_ID, DEMO_STUDIO_NAME, "Europe/Madrid", "Madrid"),
            StudioSummary(
                DEMO_STUDIO_2_ID, DEMO_STUDIO_2_NAME, "Europe/Madrid", "Valencia"
            ),
        ]
    )
    client.async_get_studio_detail = AsyncMock(
        return_value=make_studio_detail(studio_id, studio_name)
    )
    client.async_get_occupancy = AsyncMock(
        return_value=make_occupancy(revealed=occupancy_revealed)
    )
    client.async_get_membership_summary = AsyncMock(
        return_value=(
            MembershipSummary(
                plan_name="PF Demo Plan",
                renewal_date=date.today() + timedelta(days=20),
                active=True,
            )
            if member_mode
            else None
        )
    )
    client.async_get_benefits = AsyncMock(
        return_value=[
            BenefitSummary(DEMO_BENEFIT_MEN_ID, "PF Cuts Hombre", 20, "PF CUTS", True),
            BenefitSummary(DEMO_BENEFIT_WOMEN_ID, "PF CUTS Mujer", 20, "PF CUTS", True),
        ]
    )
    client.async_get_benefit_availability = AsyncMock(
        side_effect=lambda sid, bid, **kw: make_availability(
            studio_id=sid,
            benefit_id=bid,
            benefit_name=(
                "PF Cuts Hombre" if bid == DEMO_BENEFIT_MEN_ID else "PF CUTS Mujer"
            ),
            slots=slots,
        )
    )
    client.async_get_courses = AsyncMock(
        return_value=[make_course(studio_id, studio_name)]
    )
    client.async_verify_member_account = AsyncMock(
        return_value=("abcdef0123456789", DEMO_STUDIO_ID)
    )
    client.async_get_bookings = AsyncMock(
        return_value=list(bookings) if bookings is not None else [make_booking()]
    )
    client.async_get_cancellation_rule = AsyncMock(
        return_value=CancellationRule(
            status=CancellationPolicyStatus.ALLOWED, can_cancel=True
        )
    )
    client.async_book_single_appointment = AsyncMock(return_value={"status": "BOOKED"})
    client.async_book_course = AsyncMock(return_value={"status": "BOOKED"})
    client.async_cancel_booking = AsyncMock(return_value=None)
    client.async_get_attendance_summary = AsyncMock(
        return_value=AttendanceSummary(
            visits_this_week=2,
            visits_30_days=9,
            visits_year=64,
            current_week_streak=5,
            last_visit_date=date.today() - timedelta(days=1),
            days_since_last_visit=1,
            checked_at=datetime.now(UTC),
        )
    )
    return client
