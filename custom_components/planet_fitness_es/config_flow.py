"""Config, options, reconfigure, and reauth flows for Planet Fitness España."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    PlanetFitnessAuthError,
    PlanetFitnessClient,
    PlanetFitnessError,
    PlanetFitnessPermissionError,
)
from .const import (
    ALL_WEEKDAYS,
    AUTH_MODE_MEMBER,
    AUTH_MODE_PUBLIC,
    CONF_ACCOUNT_HASH,
    CONF_ALLOW_BOOKING_WRITES,
    CONF_AUTH_MODE,
    CONF_BENEFIT_IDS,
    CONF_BOOKINGS_SCAN_INTERVAL,
    CONF_CLUB_SCAN_INTERVAL,
    CONF_COURSES_SCAN_INTERVAL,
    CONF_CUTS_SCAN_INTERVAL,
    CONF_CUTS_TIME_FROM,
    CONF_CUTS_TIME_TO,
    CONF_CUTS_WEEKDAYS,
    CONF_EMAIL,
    CONF_ENABLE_ATTENDANCE,
    CONF_HORIZON_DAYS,
    CONF_PASSWORD,
    CONF_STUDIO_ID,
    CONF_STUDIO_NAME,
    CONF_STUDIO_TIMEZONE,
    CONFIG_VERSION,
    DEFAULT_BOOKINGS_SCAN_INTERVAL,
    DEFAULT_CLUB_SCAN_INTERVAL,
    DEFAULT_COURSES_SCAN_INTERVAL,
    DEFAULT_CUTS_SCAN_INTERVAL,
    DEFAULT_CUTS_TIME_FROM,
    DEFAULT_CUTS_TIME_TO,
    DEFAULT_HORIZON_DAYS,
    DEFAULT_TIMEZONE,
    DOMAIN,
    MAX_BOOKINGS_SCAN_INTERVAL,
    MAX_CLUB_SCAN_INTERVAL,
    MAX_COURSES_SCAN_INTERVAL,
    MAX_CUTS_SCAN_INTERVAL,
    MAX_HORIZON_DAYS,
    MIN_BOOKINGS_SCAN_INTERVAL,
    MIN_CLUB_SCAN_INTERVAL,
    MIN_COURSES_SCAN_INTERVAL,
    MIN_CUTS_SCAN_INTERVAL,
    MIN_HORIZON_DAYS,
)
from .models import BenefitSummary, StudioSummary

_LOGGER = logging.getLogger(__name__)


class PlanetFitnessConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle config, reconfigure, and reauth flows for Planet Fitness España."""

    VERSION = CONFIG_VERSION

    def __init__(self) -> None:
        self._auth_mode: str = AUTH_MODE_PUBLIC
        self._email: str | None = None
        self._password: str | None = None
        self._account_hash: str | None = None
        self._home_studio_id: int | None = None
        self._studios: list[StudioSummary] = []
        self._selected_studio: StudioSummary | None = None
        self._benefits: list[BenefitSummary] = []
        self._reconfigure_entry: ConfigEntry | None = None

    def _make_client(
        self, email: str | None = None, password: str | None = None
    ) -> PlanetFitnessClient:
        return PlanetFitnessClient(
            async_get_clientsession(self.hass), email=email, password=password
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose between public club mode or authenticated member mode."""
        if user_input is not None:
            self._auth_mode = user_input[CONF_AUTH_MODE]
            if self._auth_mode == AUTH_MODE_MEMBER:
                return await self.async_step_credentials()
            return await self.async_step_club()

        schema = vol.Schema(
            {
                vol.Required(CONF_AUTH_MODE, default=AUTH_MODE_PUBLIC): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=AUTH_MODE_PUBLIC,
                                label="Club público (sin credenciales)",
                            ),
                            SelectOptionDict(
                                value=AUTH_MODE_MEMBER,
                                label="Cuenta de socio (miembro.planetfitness.es)",
                            ),
                        ],
                        mode=SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate member credentials strictly against miembro.planetfitness.es."""
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            password = user_input[CONF_PASSWORD]
            client = self._make_client(email=email, password=password)
            try:
                account_hash, home_studio_id = (
                    await client.async_verify_member_account()
                )
            except PlanetFitnessAuthError:
                errors["base"] = "invalid_auth"
            except PlanetFitnessPermissionError:
                errors["base"] = "forbidden"
            except PlanetFitnessError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during member login")
                errors["base"] = "unknown"
            else:
                self._email = email
                self._password = password
                self._account_hash = account_hash
                self._home_studio_id = home_studio_id
                return await self.async_step_club()

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL, default=self._email or ""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.EMAIL)
                ),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id="credentials", data_schema=schema, errors=errors
        )

    async def async_step_club(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select a Planet Fitness España club discovered dynamically from the portal."""
        errors: dict[str, str] = {}
        if not self._studios:
            client = self._make_client(email=self._email, password=self._password)
            try:
                self._studios = await client.async_get_studios()
            except PlanetFitnessError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error loading clubs")
                errors["base"] = "unknown"

        if user_input is not None and self._studios:
            studio_id = int(user_input[CONF_STUDIO_ID])
            studio = next(
                (s for s in self._studios if s.studio_id == studio_id), None
            )
            if studio is None:
                errors["base"] = "invalid_club"
            else:
                self._selected_studio = studio
                return await self.async_step_services()

        if not self._studios:
            return self.async_abort(reason="cannot_connect")

        options = [
            SelectOptionDict(value=str(s.studio_id), label=s.name)
            for s in self._studios
        ]
        default_id = str(
            self._home_studio_id
            if self._home_studio_id
            and any(s.studio_id == self._home_studio_id for s in self._studios)
            else self._studios[0].studio_id
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_STUDIO_ID, default=default_id): SelectSelector(
                    SelectSelectorConfig(
                        options=options, mode=SelectSelectorMode.DROPDOWN
                    )
                )
            }
        )
        return self.async_show_form(step_id="club", data_schema=schema, errors=errors)

    async def async_step_services(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select bookable services (e.g. PF Cuts) discovered for the selected club."""
        assert self._selected_studio is not None
        errors: dict[str, str] = {}

        if not self._benefits:
            client = self._make_client(email=self._email, password=self._password)
            try:
                self._benefits = await client.async_get_benefits(
                    self._selected_studio.studio_id
                )
            except PlanetFitnessError:
                errors["base"] = "cannot_connect"
                self._benefits = []

        if user_input is not None:
            raw_ids = user_input.get(CONF_BENEFIT_IDS, [])
            benefit_ids = [int(b) for b in raw_ids]
            return await self._async_finish_entry(benefit_ids)

        if not self._benefits:
            return await self._async_finish_entry([])

        options = [
            SelectOptionDict(
                value=str(b.benefit_id),
                label=(
                    f"{b.name} ({b.duration_minutes} min)"
                    if b.duration_minutes
                    else b.name
                ),
            )
            for b in self._benefits
        ]
        default_ids = [str(b.benefit_id) for b in self._benefits]
        if self._reconfigure_entry is not None:
            existing = self._reconfigure_entry.data.get(CONF_BENEFIT_IDS)
            if isinstance(existing, list):
                valid_set = {str(b.benefit_id) for b in self._benefits}
                default_ids = [str(i) for i in existing if str(i) in valid_set]

        schema = vol.Schema(
            {
                vol.Optional(CONF_BENEFIT_IDS, default=default_ids): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="services", data_schema=schema, errors=errors
        )

    async def _async_finish_entry(self, benefit_ids: list[int]) -> ConfigFlowResult:
        assert self._selected_studio is not None
        studio = self._selected_studio

        if self._auth_mode == AUTH_MODE_MEMBER and self._account_hash:
            unique_id = f"member:{studio.studio_id}:{self._account_hash}"
            title = f"{studio.name} (Socio)"
        else:
            unique_id = f"club:{studio.studio_id}"
            title = studio.name

        data: dict[str, Any] = {
            CONF_AUTH_MODE: self._auth_mode,
            CONF_STUDIO_ID: studio.studio_id,
            CONF_STUDIO_NAME: studio.name,
            CONF_STUDIO_TIMEZONE: studio.zone_id or DEFAULT_TIMEZONE,
            CONF_BENEFIT_IDS: benefit_ids,
        }
        if self._auth_mode == AUTH_MODE_MEMBER:
            data[CONF_EMAIL] = self._email
            data[CONF_PASSWORD] = self._password
            data[CONF_ACCOUNT_HASH] = self._account_hash

        if self._reconfigure_entry is not None:
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return self.async_update_reload_and_abort(
                self._reconfigure_entry,
                data_updates=data,
            )

        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=title, data=data)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow updating monitored services (and credentials in member mode)."""
        entry = self._get_reconfigure_entry()
        self._reconfigure_entry = entry
        self._auth_mode = str(entry.data.get(CONF_AUTH_MODE, AUTH_MODE_PUBLIC))
        self._email = entry.data.get(CONF_EMAIL)
        self._password = entry.data.get(CONF_PASSWORD)
        self._account_hash = entry.data.get(CONF_ACCOUNT_HASH)
        self._selected_studio = StudioSummary(
            studio_id=int(entry.data[CONF_STUDIO_ID]),
            name=str(entry.data.get(CONF_STUDIO_NAME, "")),
            zone_id=str(entry.data.get(CONF_STUDIO_TIMEZONE, DEFAULT_TIMEZONE)),
        )
        return await self.async_step_services()

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Trigger reauthentication when member credentials expire."""
        self._email = entry_data.get(CONF_EMAIL)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm updated credentials for an existing member config entry."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()

        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            password = user_input[CONF_PASSWORD]
            client = self._make_client(email=email, password=password)
            try:
                account_hash, _ = await client.async_verify_member_account()
            except PlanetFitnessAuthError:
                errors["base"] = "invalid_auth"
            except PlanetFitnessPermissionError:
                errors["base"] = "forbidden"
            except PlanetFitnessError:
                errors["base"] = "cannot_connect"
            else:
                expected_hash = entry.data.get(CONF_ACCOUNT_HASH)
                if expected_hash and account_hash != expected_hash:
                    errors["base"] = "wrong_account"
                else:
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates={
                            CONF_EMAIL: email,
                            CONF_PASSWORD: password,
                            CONF_ACCOUNT_HASH: account_hash,
                        },
                    )

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL, default=self._email or ""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.EMAIL)
                ),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=schema, errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return PlanetFitnessOptionsFlow()


class PlanetFitnessOptionsFlow(OptionsFlow):
    """Configure polling intervals, PF Cuts horizon, and opt-in member features."""

    @staticmethod
    def _valid_hhmm(value: str) -> bool:
        if not re.fullmatch(r"\d{2}:\d{2}", value):
            return False
        hour, minute = int(value[:2]), int(value[3:])
        return 0 <= hour <= 23 and 0 <= minute <= 59

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            t_from = str(user_input.get(CONF_CUTS_TIME_FROM) or DEFAULT_CUTS_TIME_FROM).strip()
            t_to = str(user_input.get(CONF_CUTS_TIME_TO) or DEFAULT_CUTS_TIME_TO).strip()
            if not self._valid_hhmm(t_from) or not self._valid_hhmm(t_to) or t_from > t_to:
                errors["base"] = "invalid_time_range"
            else:
                cleaned = {
                    CONF_CUTS_SCAN_INTERVAL: int(user_input[CONF_CUTS_SCAN_INTERVAL]),
                    CONF_CLUB_SCAN_INTERVAL: int(user_input[CONF_CLUB_SCAN_INTERVAL]),
                    CONF_COURSES_SCAN_INTERVAL: int(user_input[CONF_COURSES_SCAN_INTERVAL]),
                    CONF_HORIZON_DAYS: int(user_input[CONF_HORIZON_DAYS]),
                    CONF_CUTS_WEEKDAYS: list(
                        user_input.get(CONF_CUTS_WEEKDAYS) or ALL_WEEKDAYS
                    ),
                    CONF_CUTS_TIME_FROM: t_from,
                    CONF_CUTS_TIME_TO: t_to,
                }
                if self.config_entry.data.get(CONF_AUTH_MODE) == AUTH_MODE_MEMBER:
                    cleaned[CONF_BOOKINGS_SCAN_INTERVAL] = int(
                        user_input[CONF_BOOKINGS_SCAN_INTERVAL]
                    )
                    cleaned[CONF_ALLOW_BOOKING_WRITES] = bool(
                        user_input[CONF_ALLOW_BOOKING_WRITES]
                    )
                    cleaned[CONF_ENABLE_ATTENDANCE] = bool(
                        user_input[CONF_ENABLE_ATTENDANCE]
                    )
                return self.async_create_entry(data=cleaned)

        opts = self.config_entry.options
        fields: dict[Any, Any] = {
            vol.Required(
                CONF_CUTS_SCAN_INTERVAL,
                default=opts.get(CONF_CUTS_SCAN_INTERVAL, DEFAULT_CUTS_SCAN_INTERVAL),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_CUTS_SCAN_INTERVAL,
                    max=MAX_CUTS_SCAN_INTERVAL,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="min",
                )
            ),
            vol.Required(
                CONF_HORIZON_DAYS,
                default=opts.get(CONF_HORIZON_DAYS, DEFAULT_HORIZON_DAYS),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_HORIZON_DAYS,
                    max=MAX_HORIZON_DAYS,
                    step=1,
                    mode=NumberSelectorMode.SLIDER,
                    unit_of_measurement="d",
                )
            ),
            vol.Required(
                CONF_CUTS_WEEKDAYS,
                default=opts.get(CONF_CUTS_WEEKDAYS, list(ALL_WEEKDAYS)),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value="mon", label="Lunes"),
                        SelectOptionDict(value="tue", label="Martes"),
                        SelectOptionDict(value="wed", label="Miércoles"),
                        SelectOptionDict(value="thu", label="Jueves"),
                        SelectOptionDict(value="fri", label="Viernes"),
                        SelectOptionDict(value="sat", label="Sábado"),
                        SelectOptionDict(value="sun", label="Domingo"),
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_CUTS_TIME_FROM,
                default=opts.get(CONF_CUTS_TIME_FROM, DEFAULT_CUTS_TIME_FROM),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Required(
                CONF_CUTS_TIME_TO,
                default=opts.get(CONF_CUTS_TIME_TO, DEFAULT_CUTS_TIME_TO),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Required(
                CONF_CLUB_SCAN_INTERVAL,
                default=opts.get(CONF_CLUB_SCAN_INTERVAL, DEFAULT_CLUB_SCAN_INTERVAL),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_CLUB_SCAN_INTERVAL,
                    max=MAX_CLUB_SCAN_INTERVAL,
                    step=5,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="min",
                )
            ),
            vol.Required(
                CONF_COURSES_SCAN_INTERVAL,
                default=opts.get(
                    CONF_COURSES_SCAN_INTERVAL, DEFAULT_COURSES_SCAN_INTERVAL
                ),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_COURSES_SCAN_INTERVAL,
                    max=MAX_COURSES_SCAN_INTERVAL,
                    step=15,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="min",
                )
            ),
        }

        if self.config_entry.data.get(CONF_AUTH_MODE) == AUTH_MODE_MEMBER:
            fields[
                vol.Required(
                    CONF_BOOKINGS_SCAN_INTERVAL,
                    default=opts.get(
                        CONF_BOOKINGS_SCAN_INTERVAL, DEFAULT_BOOKINGS_SCAN_INTERVAL
                    ),
                )
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=MIN_BOOKINGS_SCAN_INTERVAL,
                    max=MAX_BOOKINGS_SCAN_INTERVAL,
                    step=5,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="min",
                )
            )
            fields[
                vol.Required(
                    CONF_ALLOW_BOOKING_WRITES,
                    default=opts.get(CONF_ALLOW_BOOKING_WRITES, False),
                )
            ] = BooleanSelector()
            fields[
                vol.Required(
                    CONF_ENABLE_ATTENDANCE,
                    default=opts.get(CONF_ENABLE_ATTENDANCE, False),
                )
            ] = BooleanSelector()

        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(fields), errors=errors
        )
