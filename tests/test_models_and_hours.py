"""Unit tests for models, Java ZonedDateTime parsing, DST, and club hours."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.planet_fitness_es.hours import build_club_hours
from custom_components.planet_fitness_es.models import (
    ClosingPeriod,
    OpeningHourEntry,
    build_portal_url,
    opaque_hash,
    parse_magicline_datetime,
)


def test_parse_magicline_zoned_datetime_cet_and_cest() -> None:
    winter = parse_magicline_datetime("2026-12-28T07:20:00.000+01:00[Europe/Madrid]")
    assert winter is not None
    assert winter.year == 2026 and winter.hour == 7 and winter.minute == 20
    assert winter.utcoffset().total_seconds() == 3600

    summer = parse_magicline_datetime("2026-07-15T18:40:00.000+02:00[Europe/Madrid]")
    assert summer is not None
    assert summer.hour == 18 and summer.minute == 40
    assert summer.utcoffset().total_seconds() == 7200

    assert parse_magicline_datetime("not-a-date") is None
    assert parse_magicline_datetime(None) is None


def test_portal_url_origin_validation() -> None:
    assert (
        build_portal_url("/appointment/12345")
        == "https://miembro.planetfitness.es/appointment/12345"
    )
    with pytest.raises(ValueError):
        build_portal_url("/appointment/12345?token=secret")
    with pytest.raises(ValueError):
        build_portal_url("//evil.example.com/phish")


def test_opaque_hash_hides_input() -> None:
    digest = opaque_hash("planet-fitness-eu:member@example.com")
    assert len(digest) == 16
    assert "member" not in digest
    assert "@" not in digest


def test_club_hours_midnight_and_dst_transitions() -> None:
    tz = ZoneInfo("Europe/Madrid")
    hours = build_club_hours(
        opening_hours=(
            OpeningHourEntry("MONDAY", "FRIDAY", "06:00:00", "00:00:00"),
            OpeningHourEntry("SATURDAY", "SUNDAY", "08:00:00", "20:00:00"),
        ),
        closing_periods=(ClosingPeriod(date(2026, 12, 25), date(2026, 12, 25)),),
    )

    # Normal weekday open at 23:30, closed at 05:30
    assert hours.is_open_at(datetime(2026, 12, 28, 23, 30, tzinfo=tz)) is True
    assert hours.is_open_at(datetime(2026, 12, 28, 5, 30, tzinfo=tz)) is False

    # Closed on holiday closing period
    assert hours.is_open_at(datetime(2026, 12, 25, 12, 0, tzinfo=tz)) is False
    assert hours.today_windows(date(2026, 12, 25)) == []
    assert hours.is_closed_range(date(2026, 12, 25), date(2026, 12, 25)) is True

    # Spring-forward DST Sunday (2026-03-29 in Europe/Madrid: 02:00 -> 03:00)
    pre_dst = datetime(2026, 3, 29, 1, 30, tzinfo=tz)
    nxt = hours.next_change(pre_dst)
    assert nxt is not None
    assert nxt.hour == 8 and nxt.minute == 0
    assert nxt.utcoffset().total_seconds() == 7200

    # Fall-back DST Sunday (2026-10-25 in Europe/Madrid: 03:00 -> 02:00)
    fall_morning = datetime(2026, 10, 25, 8, 30, tzinfo=tz)
    assert hours.is_open_at(fall_morning) is True
    nxt_close = hours.next_change(fall_morning)
    assert nxt_close is not None
    assert nxt_close.hour == 20 and nxt_close.utcoffset().total_seconds() == 3600
