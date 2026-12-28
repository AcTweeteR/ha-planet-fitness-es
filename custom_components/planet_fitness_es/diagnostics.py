"""Redacted diagnostics for Planet Fitness España.

Redaction structure inspired by planet_fitness_ha (MIT License, Copyright 2026 sharpsan).
Credentials, tokens, emails, account hashes, personal names, member numbers, contract IDs,
and individual booking identifiers are stripped before export.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_ACCOUNT_HASH, CONF_EMAIL, CONF_PASSWORD
from .coordinator import PlanetFitnessConfigEntry

TO_REDACT = {
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_ACCOUNT_HASH,
    "authorization",
    "cookie",
    "cookies",
    "token",
    "username",
    "password",
    "booking_id",
    "memberCustomerNumber",
    "customerNumber",
    "membershipNumber",
    "contractId",
    "rateId",
    "iban",
    "phone",
    "firstName",
    "lastName",
    "birthDate",
    "email",
    "address",
    "requester_id",
    "chat_id",
    "confirmation_token",
    "auth_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PlanetFitnessConfigEntry
) -> dict[str, Any]:
    """Return heavily redacted diagnostics for a config entry."""
    runtime = entry.runtime_data
    club_data = runtime.club.data
    cuts_data = runtime.cuts.data or {}
    courses_data = runtime.courses.data or []
    bookings_data = runtime.bookings.data if runtime.bookings else None
    attendance_data = runtime.attendance.data if runtime.attendance else None

    return {
        "entry": {
            "version": entry.version,
            "auth_mode": runtime.is_member_mode,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "client": {
            "request_count": runtime.client.request_count,
            "member_mode": runtime.is_member_mode,
        },
        "coordinators": {
            "club": {
                "last_update_success": runtime.club.last_update_success,
                "last_error_code": runtime.club.last_error_code,
                "last_successful_update": (
                    runtime.club.last_successful_update.isoformat()
                    if runtime.club.last_successful_update
                    else None
                ),
                "opening_hours_rules": (
                    len(club_data.detail.opening_hours) if club_data else 0
                ),
                "occupancy_revealed": (
                    club_data.occupancy.revealed if club_data else None
                ),
                "occupancy_level": (
                    club_data.occupancy.level.value if club_data else None
                ),
                "historic_days_count": (
                    len(club_data.occupancy.historic_weekday_hourly)
                    if club_data
                    else 0
                ),
                "membership_loaded": (
                    club_data.membership is not None if club_data else False
                ),
            },
            "cuts": {
                "last_update_success": runtime.cuts.last_update_success,
                "last_error_code": runtime.cuts.last_error_code,
                "last_successful_update": (
                    runtime.cuts.last_successful_update.isoformat()
                    if runtime.cuts.last_successful_update
                    else None
                ),
                "alert_mode": runtime.cuts.alert_mode,
                "alert_cooldown_minutes": runtime.cuts.alert_cooldown_minutes,
                "alert_group_slots": runtime.cuts.alert_group_slots,
                "pending_notifications": runtime.cuts.pending_notification_count,
                "active_watches_count": runtime.watches.active_count,
                "effective_poll_interval_minutes": runtime.cuts.effective_poll_interval_minutes,
                "adaptive_polling": runtime.cuts.adaptive_polling,
                "services_monitored": len(cuts_data),
                "services_summary": [
                    {
                        "benefit_id": avail.benefit_id,
                        "status": avail.status.value,
                        "slots_count": len(avail.slots),
                        "usable": avail.usable,
                        "pricing_classification": avail.pricing.classification.value,
                    }
                    for avail in cuts_data.values()
                ],
            },
            "courses": {
                "last_update_success": runtime.courses.last_update_success,
                "last_error_code": runtime.courses.last_error_code,
                "sessions_count": len(courses_data),
            },
            "bookings": (
                {
                    "last_update_success": runtime.bookings.last_update_success,
                    "last_error_code": runtime.bookings.last_error_code,
                    "upcoming_count": len(bookings_data or []),
                }
                if runtime.bookings is not None
                else None
            ),
            "attendance": (
                {
                    "last_update_success": runtime.attendance.last_update_success,
                    "last_error_code": runtime.attendance.last_error_code,
                    "loaded": attendance_data is not None,
                }
                if runtime.attendance is not None
                else None
            ),
        },
    }
