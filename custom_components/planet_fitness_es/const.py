"""Constants for the Planet Fitness España integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "planet_fitness_es"
CONFIG_VERSION: Final = 4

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
CONF_ALERT_MODE: Final = "alert_mode"
CONF_ALERT_COOLDOWN_MINUTES: Final = "alert_cooldown_minutes"
CONF_ALERT_MAX_DAYS: Final = "alert_max_days"
CONF_ALERT_GROUP_SLOTS: Final = "alert_group_slots"
CONF_ALLOW_BOOKING_WRITES: Final = "allow_booking_writes"
CONF_ALLOW_AUTO_BOOKING: Final = "allow_auto_booking"
CONF_ALLOW_CONTINGENT_BOOKING: Final = "allow_contingent_booking"
CONF_ADAPTIVE_POLLING: Final = "adaptive_polling"
CONF_ENABLE_ALERTS: Final = "enable_alerts"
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

# Smart alert modes
ALERT_MODE_PREFERRED: Final = "preferred"
ALERT_MODE_ANY: Final = "any"
ALERT_MODE_BEFORE_NEXT_BOOKING: Final = "before_next_booking"
ALERT_MODE_NEXT_DAYS: Final = "next_days"
ALERT_MODE_BEST_ONLY: Final = "best_only"
ALERT_MODES: Final[tuple[str, ...]] = (
    ALERT_MODE_PREFERRED,
    ALERT_MODE_ANY,
    ALERT_MODE_BEFORE_NEXT_BOOKING,
    ALERT_MODE_NEXT_DAYS,
    ALERT_MODE_BEST_ONLY,
)
DEFAULT_ALERT_MODE: Final = ALERT_MODE_PREFERRED
DEFAULT_ALERT_COOLDOWN_MINUTES: Final = 0
DEFAULT_ALERT_MAX_DAYS: Final = 3
DEFAULT_ALERT_GROUP_SLOTS: Final = True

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

# Static metadata cache TTL (hours) to minimize HTTP load on Raspberry Pi
STATIC_CACHE_TTL_HOURS: Final = 6

# Provider API hard limit verified against miembro.planetfitness.es v4 endpoint
PROVIDER_MAX_RANGE_DAYS: Final = 7

# Adaptive polling intervals (minutes) when adaptive_polling is enabled
ADAPTIVE_POLL_IDLE_MINUTES: Final = 15
ADAPTIVE_POLL_FAR_MINUTES: Final = 15
ADAPTIVE_POLL_MID_MINUTES: Final = 10
ADAPTIVE_POLL_NEAR_MINUTES: Final = 5

# Confirmation tokens and autonomous watches
DEFAULT_CONFIRMATION_TTL_SECONDS: Final = 300
MAX_CONFIRMATION_TTL_SECONDS: Final = 900
MAX_ACTIVE_CONFIRMATIONS: Final = 50
MAX_ACTIVE_WATCHES: Final = 10
MAX_WATCH_HORIZON_DAYS: Final = 60
MAX_WATCH_ACTIVITY_ENTRIES: Final = 30
MAX_PROCESSED_MESSAGE_IDS: Final = 100
MAX_PERSISTED_NOTIFICATIONS: Final = 50
DEFAULT_SELECTION_TTL_MINUTES: Final = 30
MAX_PERSISTED_SLOT_KEYS: Final = 500

# Events
EVENT_SLOT_AVAILABLE: Final = f"{DOMAIN}_slot_available"
EVENT_WATCH_CREATED: Final = f"{DOMAIN}_watch_created"
EVENT_WATCH_UPDATED: Final = f"{DOMAIN}_watch_updated"
EVENT_WATCH_MATCHED: Final = f"{DOMAIN}_watch_matched"
EVENT_WATCH_BOOKED: Final = f"{DOMAIN}_watch_booked"
EVENT_WATCH_BOOKING_FAILED: Final = f"{DOMAIN}_watch_booking_failed"
EVENT_WATCH_ACTION_REQUIRED: Final = f"{DOMAIN}_watch_action_required"
EVENT_WATCH_UNKNOWN_RESULT: Final = f"{DOMAIN}_watch_unknown_result"
EVENT_WATCH_EXPIRED: Final = f"{DOMAIN}_watch_expired"

# Services
SERVICE_CHECK_AVAILABILITY: Final = "check_availability"
SERVICE_LIST_BOOKINGS: Final = "list_bookings"
SERVICE_GET_CLUB_STATUS: Final = "get_club_status"
SERVICE_GET_ATTENDANCE_SUMMARY: Final = "get_attendance_summary"
SERVICE_BOOK_APPOINTMENT: Final = "book_appointment"
SERVICE_BOOK_CLASS: Final = "book_class"
SERVICE_CANCEL_BOOKING: Final = "cancel_booking"
SERVICE_PREPARE_OPERATION: Final = "prepare_operation"
SERVICE_EXECUTE_CONFIRMED_OPERATION: Final = "execute_confirmed_operation"
SERVICE_CREATE_WATCH: Final = "create_watch"
SERVICE_LIST_WATCHES: Final = "list_watches"
SERVICE_GET_WATCH: Final = "get_watch"
SERVICE_UPDATE_WATCH: Final = "update_watch"
SERVICE_PAUSE_WATCH: Final = "pause_watch"
SERVICE_RESUME_WATCH: Final = "resume_watch"
SERVICE_CANCEL_WATCH: Final = "cancel_watch"
SERVICE_CANCEL_ALL_WATCHES: Final = "cancel_all_watches"
SERVICE_GET_WATCH_MATCHES: Final = "get_watch_matches"
SERVICE_SELECT_WATCH_SLOT: Final = "select_watch_slot"
SERVICE_AUTHORIZE_AUTO_BOOKING: Final = "authorize_auto_booking"
SERVICE_REVOKE_AUTO_BOOKING: Final = "revoke_auto_booking"
SERVICE_GET_WATCH_HISTORY: Final = "get_watch_history"
SERVICE_HANDLE_REPLY: Final = "handle_reply"
SERVICE_LIST_NOTIFICATIONS: Final = "list_notifications"
SERVICE_ACKNOWLEDGE_NOTIFICATION: Final = "acknowledge_notification"

# Request resilience
REQUEST_TIMEOUT_SECONDS: Final = 15
MAX_CONCURRENT_REQUESTS: Final = 3
MAX_READ_RETRIES: Final = 3
RECONCILE_READ_RETRIES: Final = 2
RECONCILE_READ_DELAY_SECONDS: Final = 0.5
BACKOFF_BASE_SECONDS: Final = 1.0
BACKOFF_MAX_SECONDS: Final = 30.0
SESSION_TTL_HOURS: Final = 12
