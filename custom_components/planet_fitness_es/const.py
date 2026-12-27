"""Constants for the Planet Fitness España integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "planet_fitness_es"
CONFIG_VERSION: Final = 2

PORTAL_BASE_URL: Final = "https://miembro.planetfitness.es"
PORTAL_ALLOWED_HOST: Final = "miembro.planetfitness.es"
DEFAULT_TENANT: Final = "planet-fitness-eu"
DEFAULT_TIMEZONE: Final = "Europe/Madrid"
DEFAULT_LANGUAGE: Final = "es-ES,es;q=0.9"
CLIENT_TYPE_HEADER: Final = "WEB"
PORTAL_USER_AGENT: Final = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Config entry data keys
CONF_AUTH_MODE: Final = "auth_mode"
AUTH_MODE_PUBLIC: Final = "public"
AUTH_MODE_MEMBER: Final = "member"

CONF_EMAIL: Final = "email"
CONF_PASSWORD: Final = "password"
CONF_STUDIO_ID: Final = "studio_id"
CONF_STUDIO_NAME: Final = "studio_name"
CONF_STUDIO_TIMEZONE: Final = "studio_timezone"
CONF_BENEFIT_IDS: Final = "benefit_ids"
CONF_ACCOUNT_HASH: Final = "account_hash"

# Config entry options keys
CONF_CUTS_SCAN_INTERVAL: Final = "cuts_scan_interval"
CONF_CLUB_SCAN_INTERVAL: Final = "club_scan_interval"
CONF_COURSES_SCAN_INTERVAL: Final = "courses_scan_interval"
CONF_BOOKINGS_SCAN_INTERVAL: Final = "bookings_scan_interval"
CONF_HORIZON_DAYS: Final = "horizon_days"
CONF_CUTS_WEEKDAYS: Final = "cuts_weekdays"
CONF_CUTS_TIME_FROM: Final = "cuts_time_from"
CONF_CUTS_TIME_TO: Final = "cuts_time_to"
CONF_ALLOW_BOOKING_WRITES: Final = "allow_booking_writes"
CONF_ENABLE_ATTENDANCE: Final = "enable_attendance"

ALL_WEEKDAYS: Final[tuple[str, ...]] = (
    "mon",
    "tue",
    "wed",
    "thu",
    "fri",
    "sat",
    "sun",
)
DEFAULT_CUTS_TIME_FROM: Final = "00:00"
DEFAULT_CUTS_TIME_TO: Final = "23:59"

# Defaults and bounds (minutes / days)
DEFAULT_CUTS_SCAN_INTERVAL: Final = 10
MIN_CUTS_SCAN_INTERVAL: Final = 5
MAX_CUTS_SCAN_INTERVAL: Final = 60

DEFAULT_CLUB_SCAN_INTERVAL: Final = 15
MIN_CLUB_SCAN_INTERVAL: Final = 5
MAX_CLUB_SCAN_INTERVAL: Final = 120

DEFAULT_COURSES_SCAN_INTERVAL: Final = 60
MIN_COURSES_SCAN_INTERVAL: Final = 15
MAX_COURSES_SCAN_INTERVAL: Final = 360

DEFAULT_BOOKINGS_SCAN_INTERVAL: Final = 15
MIN_BOOKINGS_SCAN_INTERVAL: Final = 5
MAX_BOOKINGS_SCAN_INTERVAL: Final = 120

DEFAULT_ATTENDANCE_SCAN_INTERVAL: Final = 360

DEFAULT_HORIZON_DAYS: Final = 14
MIN_HORIZON_DAYS: Final = 1
MAX_HORIZON_DAYS: Final = 28

# Provider API hard limit verified against miembro.planetfitness.es v4 endpoint:
# "startDate/endDate difference must not be greater than 7 days."
PROVIDER_MAX_RANGE_DAYS: Final = 7

# Events
EVENT_SLOT_AVAILABLE: Final = f"{DOMAIN}_slot_available"

# Services
SERVICE_CHECK_AVAILABILITY: Final = "check_availability"
SERVICE_LIST_BOOKINGS: Final = "list_bookings"
SERVICE_BOOK_APPOINTMENT: Final = "book_appointment"
SERVICE_BOOK_CLASS: Final = "book_class"
SERVICE_CANCEL_BOOKING: Final = "cancel_booking"

# Request resilience
REQUEST_TIMEOUT_SECONDS: Final = 15
MAX_CONCURRENT_REQUESTS: Final = 3
MAX_READ_RETRIES: Final = 3
BACKOFF_BASE_SECONDS: Final = 1.0
BACKOFF_MAX_SECONDS: Final = 30.0
SESSION_TTL_HOURS: Final = 12
