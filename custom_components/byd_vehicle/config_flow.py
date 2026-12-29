"""Config flow for BYD Vehicle."""

from __future__ import annotations

import json
import logging
from typing import Any

import voluptuous as vol
from aiohttp import CookieJar
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from pybyd import (
    VALID_CLIMATE_DURATIONS,
    BydApiError,
    BydAuthenticationError,
    BydClient,
    BydControlPasswordError,
    BydTransportError,
)
from pybyd.config import BydConfig, DeviceProfile

from .const import (
    CONF_BASE_URL,
    CONF_CLIMATE_DURATION,
    CONF_CONTROL_PIN,
    CONF_COUNTRY_CODE,
    CONF_DEBUG_DUMPS,
    CONF_DEVICE_PROFILE,
    CONF_GPS_POLL_INTERVAL,
    CONF_INBOX_NOTIFICATIONS,
    CONF_LANGUAGE,
    CONF_MQTT_ENABLED,
    CONF_POLL_INTERVAL,
    COUNTRY_OPTIONS,
    DEFAULT_CLIMATE_DURATION,
    DEFAULT_COUNTRY,
    DEFAULT_DEBUG_DUMPS,
    DEFAULT_GPS_POLL_INTERVAL,
    DEFAULT_INBOX_NOTIFICATIONS,
    DEFAULT_MQTT_ENABLED,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    get_country_connection_settings,
)
from .device_fingerprint import async_generate_device_profile

_LOGGER = logging.getLogger(__name__)

_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


_CLIMATE_DURATION_LABELS: dict[int, str] = {
    minutes: f"{minutes} min" for minutes in VALID_CLIMATE_DURATIONS
}
_CLIMATE_DURATION_LEGACY_CODE_TO_MINUTES: dict[int, int] = {
    1: 10,
    2: 15,
    3: 20,
    4: 25,
    5: 30,
}


def _normalize_climate_duration_minutes(value: Any) -> int:
    """Normalize stored climate duration values to integer minutes.

    Backwards compatible with older entries that stored a raw BYD timeSpan
    *code* (1..5) or arbitrary integers.
    """
    if value is None:
        return DEFAULT_CLIMATE_DURATION
    try:
        raw = int(value)
    except (TypeError, ValueError):
        return DEFAULT_CLIMATE_DURATION

    if raw in VALID_CLIMATE_DURATIONS:
        return raw
    if raw in _CLIMATE_DURATION_LEGACY_CODE_TO_MINUTES:
        return _CLIMATE_DURATION_LEGACY_CODE_TO_MINUTES[raw]
    return DEFAULT_CLIMATE_DURATION


def _climate_duration_default_label(value: Any) -> str:
    minutes = _normalize_climate_duration_minutes(value)
    return _CLIMATE_DURATION_LABELS.get(
        minutes,
        _CLIMATE_DURATION_LABELS[DEFAULT_CLIMATE_DURATION],
    )


def _climate_duration_label_to_minutes(label: Any) -> int:
    if isinstance(label, int):
        return _normalize_climate_duration_minutes(label)
    if not isinstance(label, str):
        return DEFAULT_CLIMATE_DURATION
    stripped = label.strip()
    if stripped in _CLIMATE_DURATION_LABELS.values():
        # "10 min" -> 10
        try:
            return int(stripped.split(" ", 1)[0])
        except (TypeError, ValueError, IndexError):
            return DEFAULT_CLIMATE_DURATION
    return _normalize_climate_duration_minutes(stripped)


def _defaults_from_input(user_input: dict[str, Any]) -> dict[str, Any]:
    """Turn submitted form values back into schema defaults.

    The form holds the country label and climate duration label, while the
    defaults hold the country code and minutes. Without this a rejected
    login cleared the form and reset the country.
    """
    defaults = dict(user_input)
    country = COUNTRY_OPTIONS.get(user_input.get(CONF_COUNTRY_CODE, ""))
    if country is not None:
        defaults[CONF_COUNTRY_CODE] = country[0]
    if CONF_CLIMATE_DURATION in user_input:
        defaults[CONF_CLIMATE_DURATION] = _climate_duration_label_to_minutes(
            user_input[CONF_CLIMATE_DURATION]
        )
    return defaults


async def _validate_input(
    hass: HomeAssistant, data: dict[str, Any], device_profile: dict[str, str]
) -> None:
    country_name = data[CONF_COUNTRY_CODE]
    country_code, language, base_url = get_country_connection_settings(country_name)
    time_zone = hass.config.time_zone or "UTC"
    config = BydConfig(
        username=data["username"],
        password=data["password"],
        base_url=base_url,
        country_code=country_code,
        language=language,
        time_zone=time_zone,
        device=DeviceProfile(**device_profile),
        control_pin=data.get(CONF_CONTROL_PIN) or None,
    )
    # own cookie jar, so the login isn't mixed with another account's cookies
    session = async_create_clientsession(
        hass, auto_cleanup=False, cookie_jar=CookieJar(unsafe=True)
    )
    try:
        async with BydClient(config, session=session) as client:
            await client.login()
            vehicles = await client.get_vehicles()
            # Verify the control PIN if one was provided.
            if data.get(CONF_CONTROL_PIN) and vehicles:
                await client.verify_command_access(vehicles[0].vin)
    finally:
        session.detach()


class BydVehicleConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Handle a config flow for BYD Vehicle."""

    VERSION = 3

    _reauth_entry: config_entries.ConfigEntry | None = None
    _device_profile: dict[str, str] | None = None

    async def _async_get_device_profile(
        self, entry: config_entries.ConfigEntry | None
    ) -> dict[str, str]:
        """Return the entry's device profile, or one generated for this flow."""
        if entry is not None and (stored := entry.data.get(CONF_DEVICE_PROFILE)):
            return stored
        # kept for the whole flow, so a retry isn't yet another device to BYD
        if self._device_profile is None:
            self._device_profile = await async_generate_device_profile(self.hass)
        return self._device_profile

    def _build_user_schema(self, defaults: dict[str, Any] | None = None) -> vol.Schema:
        defaults = defaults or {}
        country_label = DEFAULT_COUNTRY
        for label, (country_code, _language) in COUNTRY_OPTIONS.items():
            if country_code == defaults.get(CONF_COUNTRY_CODE):
                country_label = label
                break

        return vol.Schema(
            {
                vol.Required("username", default=defaults.get("username", "")): str,
                vol.Required(
                    "password", default=defaults.get("password", "")
                ): _PASSWORD_SELECTOR,
                vol.Optional(
                    CONF_CONTROL_PIN,
                    default=defaults.get(CONF_CONTROL_PIN, ""),
                ): _PASSWORD_SELECTOR,
                vol.Required(
                    CONF_COUNTRY_CODE,
                    default=country_label,
                ): vol.In(list(COUNTRY_OPTIONS)),
                vol.Optional(
                    CONF_CLIMATE_DURATION,
                    default=_climate_duration_default_label(
                        defaults.get(CONF_CLIMATE_DURATION, DEFAULT_CLIMATE_DURATION)
                    ),
                ): vol.In(list(_CLIMATE_DURATION_LABELS.values())),
                vol.Optional(
                    CONF_MQTT_ENABLED,
                    default=defaults.get(
                        CONF_MQTT_ENABLED,
                        DEFAULT_MQTT_ENABLED,
                    ),
                ): bool,
                vol.Optional(
                    CONF_INBOX_NOTIFICATIONS,
                    default=defaults.get(
                        CONF_INBOX_NOTIFICATIONS,
                        DEFAULT_INBOX_NOTIFICATIONS,
                    ),
                ): bool,
                vol.Optional(
                    CONF_DEBUG_DUMPS,
                    default=defaults.get(
                        CONF_DEBUG_DUMPS,
                        DEFAULT_DEBUG_DUMPS,
                    ),
                ): bool,
            }
        )

    def _reauth_defaults(self) -> dict[str, Any]:
        if self._reauth_entry is None:
            return {}

        options = self._reauth_entry.options
        return {
            "username": self._reauth_entry.data.get("username", ""),
            "password": self._reauth_entry.data.get("password", ""),
            CONF_COUNTRY_CODE: self._reauth_entry.data.get(
                CONF_COUNTRY_CODE,
                COUNTRY_OPTIONS[DEFAULT_COUNTRY][0],
            ),
            CONF_CONTROL_PIN: self._reauth_entry.data.get(CONF_CONTROL_PIN, ""),
            CONF_CLIMATE_DURATION: options.get(
                CONF_CLIMATE_DURATION,
                DEFAULT_CLIMATE_DURATION,
            ),
            CONF_MQTT_ENABLED: options.get(
                CONF_MQTT_ENABLED,
                DEFAULT_MQTT_ENABLED,
            ),
            CONF_DEBUG_DUMPS: options.get(
                CONF_DEBUG_DUMPS,
                DEFAULT_DEBUG_DUMPS,
            ),
            CONF_INBOX_NOTIFICATIONS: options.get(
                CONF_INBOX_NOTIFICATIONS,
                DEFAULT_INBOX_NOTIFICATIONS,
            ),
        }

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle the user step of the config flow."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                device_profile = await self._async_get_device_profile(
                    self._reauth_entry
                )
                await _validate_input(self.hass, user_input, device_profile)
            except BydAuthenticationError as exc:
                # carries the server's code, eg wrong country or password
                _LOGGER.warning("BYD login rejected: %s", exc)
                errors["base"] = "invalid_auth"
            except BydControlPasswordError:
                errors["base"] = "invalid_control_pin"
            except json.JSONDecodeError:
                _LOGGER.warning(
                    "JSONDecodeError during validation – likely an invalid control PIN"
                )
                errors["base"] = "invalid_control_pin"
            except (BydApiError, BydTransportError) as exc:
                _LOGGER.warning("BYD API error during validation: %s", exc)
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during validation")
                errors["base"] = "unknown"
            else:
                country_name = user_input[CONF_COUNTRY_CODE]
                country_code, language, base_url = get_country_connection_settings(
                    country_name
                )
                await self.async_set_unique_id(f"{user_input['username']}@{base_url}")
                if self._reauth_entry is None:
                    self._abort_if_unique_id_configured()
                else:
                    self._abort_if_unique_id_mismatch(reason="wrong_account")

                    updated_data = {
                        **self._reauth_entry.data,
                        "username": user_input["username"],
                        "password": user_input["password"],
                        CONF_BASE_URL: base_url,
                        CONF_COUNTRY_CODE: country_code,
                        CONF_LANGUAGE: language,
                        CONF_CONTROL_PIN: user_input.get(CONF_CONTROL_PIN, ""),
                        CONF_DEVICE_PROFILE: device_profile,
                    }
                    updated_options = {
                        **self._reauth_entry.options,
                        CONF_CLIMATE_DURATION: _climate_duration_label_to_minutes(
                            user_input[CONF_CLIMATE_DURATION]
                        ),
                        CONF_MQTT_ENABLED: user_input[CONF_MQTT_ENABLED],
                        CONF_DEBUG_DUMPS: user_input[CONF_DEBUG_DUMPS],
                        CONF_INBOX_NOTIFICATIONS: user_input[CONF_INBOX_NOTIFICATIONS],
                    }

                    self.hass.config_entries.async_update_entry(
                        self._reauth_entry,
                        data=updated_data,
                        options=updated_options,
                    )
                    await self.hass.config_entries.async_reload(
                        self._reauth_entry.entry_id
                    )
                    return self.async_abort(reason="reauth_successful")

                return self.async_create_entry(
                    title=user_input["username"],
                    data={
                        "username": user_input["username"],
                        "password": user_input["password"],
                        CONF_BASE_URL: base_url,
                        CONF_COUNTRY_CODE: country_code,
                        CONF_LANGUAGE: language,
                        CONF_DEVICE_PROFILE: device_profile,
                        CONF_CONTROL_PIN: user_input.get(CONF_CONTROL_PIN, ""),
                    },
                    options={
                        CONF_POLL_INTERVAL: DEFAULT_POLL_INTERVAL,
                        CONF_GPS_POLL_INTERVAL: DEFAULT_GPS_POLL_INTERVAL,
                        CONF_CLIMATE_DURATION: _climate_duration_label_to_minutes(
                            user_input[CONF_CLIMATE_DURATION]
                        ),
                        CONF_MQTT_ENABLED: user_input[CONF_MQTT_ENABLED],
                        CONF_DEBUG_DUMPS: user_input[CONF_DEBUG_DUMPS],
                        CONF_INBOX_NOTIFICATIONS: user_input[CONF_INBOX_NOTIFICATIONS],
                    },
                )

        defaults = (
            self._reauth_defaults()
            if user_input is None
            else _defaults_from_input(user_input)
        )
        data_schema = self._build_user_schema(defaults)

        return self.async_show_form(
            step_id="user", data_schema=data_schema, errors=errors
        )

    async def async_step_reauth(
        self, _: dict[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Handle re-authentication flow."""
        self._reauth_entry = self._get_reauth_entry()
        return await self.async_step_user()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle reconfiguration (e.g. updating the Control PIN)."""
        errors: dict[str, str] = {}
        reconfigure_entry = self._get_reconfigure_entry()

        if user_input is not None:
            try:
                device_profile = await self._async_get_device_profile(reconfigure_entry)
                await _validate_input(self.hass, user_input, device_profile)
            except BydAuthenticationError as exc:
                # carries the server's code, eg wrong country or password
                _LOGGER.warning("BYD login rejected: %s", exc)
                errors["base"] = "invalid_auth"
            except BydControlPasswordError:
                errors["base"] = "invalid_control_pin"
            except json.JSONDecodeError:
                _LOGGER.warning(
                    "JSONDecodeError during reconfigure validation — "
                    "likely an invalid control PIN"
                )
                errors["base"] = "invalid_control_pin"
            except (BydApiError, BydTransportError) as exc:
                _LOGGER.warning("BYD API error during reconfigure: %s", exc)
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during reconfigure")
                errors["base"] = "unknown"
            else:
                country_name = user_input[CONF_COUNTRY_CODE]
                country_code, language, base_url = get_country_connection_settings(
                    country_name
                )
                updated_data = {
                    **reconfigure_entry.data,
                    "username": user_input["username"],
                    "password": user_input["password"],
                    CONF_BASE_URL: base_url,
                    CONF_COUNTRY_CODE: country_code,
                    CONF_LANGUAGE: language,
                    CONF_CONTROL_PIN: user_input.get(CONF_CONTROL_PIN, ""),
                    CONF_DEVICE_PROFILE: device_profile,
                }
                updated_options = {
                    **reconfigure_entry.options,
                    CONF_CLIMATE_DURATION: _climate_duration_label_to_minutes(
                        user_input[CONF_CLIMATE_DURATION]
                    ),
                    CONF_MQTT_ENABLED: user_input[CONF_MQTT_ENABLED],
                    CONF_DEBUG_DUMPS: user_input[CONF_DEBUG_DUMPS],
                    CONF_INBOX_NOTIFICATIONS: user_input[CONF_INBOX_NOTIFICATIONS],
                }

                self.hass.config_entries.async_update_entry(
                    reconfigure_entry,
                    data=updated_data,
                    options=updated_options,
                )
                await self.hass.config_entries.async_reload(reconfigure_entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")

        defaults = {
            "username": reconfigure_entry.data.get("username", ""),
            "password": reconfigure_entry.data.get("password", ""),
            CONF_COUNTRY_CODE: reconfigure_entry.data.get(
                CONF_COUNTRY_CODE,
                COUNTRY_OPTIONS[DEFAULT_COUNTRY][0],
            ),
            CONF_CONTROL_PIN: reconfigure_entry.data.get(CONF_CONTROL_PIN, ""),
            CONF_CLIMATE_DURATION: reconfigure_entry.options.get(
                CONF_CLIMATE_DURATION,
                DEFAULT_CLIMATE_DURATION,
            ),
            CONF_MQTT_ENABLED: reconfigure_entry.options.get(
                CONF_MQTT_ENABLED,
                DEFAULT_MQTT_ENABLED,
            ),
            CONF_DEBUG_DUMPS: reconfigure_entry.options.get(
                CONF_DEBUG_DUMPS,
                DEFAULT_DEBUG_DUMPS,
            ),
            CONF_INBOX_NOTIFICATIONS: reconfigure_entry.options.get(
                CONF_INBOX_NOTIFICATIONS,
                DEFAULT_INBOX_NOTIFICATIONS,
            ),
        }
        if user_input is not None:
            defaults = _defaults_from_input(user_input)
        data_schema = self._build_user_schema(defaults)

        return self.async_show_form(
            step_id="reconfigure", data_schema=data_schema, errors=errors
        )
