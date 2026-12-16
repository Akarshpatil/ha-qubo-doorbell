"""Config flow for Qubo Doorbell."""
from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import Any
import uuid

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from qubopy import QuboAuth, QuboAuthError, QuboClient, QuboConnectionError

from .const import (
    AUTH_PHONE,
    CONF_ACCESS_TOKEN,
    CONF_AUTH_METHOD,
    CONF_DEVICE_ID,
    CONF_EXPIRES_AT,
    CONF_HISTORY_ENABLED,
    CONF_HISTORY_FOLDER,
    CONF_HISTORY_MAX_MB,
    CONF_ISD_CODE,
    CONF_MOTION_COOLDOWN,
    CONF_MOTION_SNAPSHOTS,
    CONF_PHONE,
    CONF_REFRESH_TOKEN,
    CONF_USER_UUID,
    CONF_VIDEO_ENABLED,
    CONF_VIDEO_MAX_MB,
    CONF_VIDEO_SECONDS,
    DEFAULT_HISTORY_ENABLED,
    DEFAULT_HISTORY_FOLDER,
    DEFAULT_HISTORY_MAX_MB,
    DEFAULT_ISD_CODE,
    DEFAULT_MOTION_COOLDOWN,
    DEFAULT_MOTION_SNAPSHOTS,
    DEFAULT_VIDEO_ENABLED,
    DEFAULT_VIDEO_MAX_MB,
    DEFAULT_VIDEO_SECONDS,
    DEVICE_ATTRIBUTE,
    DOMAIN,
)
from .history import valid_folder

_LOGGER = logging.getLogger(__name__)

SCHEMA = vol.Schema({vol.Required(CONF_EMAIL): str, vol.Required(CONF_PASSWORD): str})
PHONE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PHONE): str,
        vol.Required(CONF_ISD_CODE, default=DEFAULT_ISD_CODE): str,
    }
)
OTP_SCHEMA = vol.Schema({vol.Required("otp"): str})


async def _validate(hass, email: str, password: str, device_id: str) -> tuple[str, list[str]]:
    session = async_get_clientsession(hass)
    auth = QuboAuth(device_id=device_id, session=session)
    tokens = await auth.login_with_email(email, password, device_attribute=DEVICE_ATTRIBUTE)
    devices = await QuboClient(auth, session=session).get_all_devices()
    return tokens.user_uuid, [f"{d.info.name} ({d.info.model})" for d in devices]


def clean_isd(isd_code: str) -> str:
    """Return the country code as '+<digits>'."""
    digits = re.sub(r"\D", "", isd_code or "")
    return f"+{digits}" if digits else DEFAULT_ISD_CODE


def clean_phone(phone: str, isd_code: str) -> str:
    """Return the number as Qubo wants it: digits only, without the country code or a leading 0."""
    digits = re.sub(r"\D", "", phone or "")
    country = re.sub(r"\D", "", isd_code or "")
    if country and digits.startswith(country) and len(digits) > 10:
        digits = digits[len(country):]
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def _profile_label(profile: dict[str, Any]) -> str:
    return str(
        profile.get("email")
        or profile.get("username")
        or profile.get("name")
        or profile.get("uuid")
        or "Qubo account"
    )


class QuboDoorbellConfigFlow(ConfigFlow, domain=DOMAIN):
    """Sign in to Qubo with email + password, or with a phone number and an SMS code."""

    VERSION = 1

    def __init__(self) -> None:
        self._phone = ""
        self._isd = DEFAULT_ISD_CODE
        self._device_id = ""
        self._otp_session: str | None = None
        self._profiles: list[dict[str, Any]] = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return QuboOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask how the account signs in to the Qubo app."""
        return self.async_show_menu(step_id="user", menu_options=["email", "phone"])

    async def async_step_email(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            device_id = uuid.uuid4().hex
            try:
                user_uuid, devices = await _validate(
                    self.hass, user_input[CONF_EMAIL], user_input[CONF_PASSWORD], device_id
                )
            except QuboAuthError:
                errors["base"] = "invalid_auth"
            except (QuboConnectionError, OSError):
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(user_uuid)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Qubo ({user_input[CONF_EMAIL]})",
                    data={**user_input, CONF_DEVICE_ID: device_id},
                    description_placeholders={"devices": ", ".join(devices)},
                )
        return self.async_show_form(step_id="email", data_schema=SCHEMA, errors=errors)

    async def async_step_phone(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Take the phone number and have Qubo text a code to it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._isd = clean_isd(user_input.get(CONF_ISD_CODE, DEFAULT_ISD_CODE))
            self._phone = clean_phone(user_input[CONF_PHONE], self._isd)
            if len(self._phone) < 6:
                errors[CONF_PHONE] = "invalid_phone"
            else:
                self._device_id = uuid.uuid4().hex
                errors = await self._async_send_otp()
                if not errors:
                    return await self.async_step_otp()
        return self.async_show_form(
            step_id="phone",
            data_schema=self.add_suggested_values_to_schema(PHONE_SCHEMA, user_input or {}),
            errors=errors,
        )

    async def _async_send_otp(self) -> dict[str, str]:
        auth = QuboAuth(device_id=self._device_id, session=async_get_clientsession(self.hass))
        try:
            res = await auth.request_phone_otp(
                self._phone, isd_code=self._isd, device_attribute=DEVICE_ATTRIBUTE
            )
        except QuboAuthError as err:
            _LOGGER.warning("Qubo would not send a code: %s", err)
            return {"base": "otp_request_failed"}
        except (QuboConnectionError, OSError):
            return {"base": "cannot_connect"}
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error asking Qubo for a code")
            return {"base": "unknown"}
        self._otp_session = res.get("uuid") if isinstance(res, dict) else None
        return {}

    async def async_step_otp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Check the code Qubo texted."""
        errors: dict[str, str] = {}
        if user_input is not None:
            otp = re.sub(r"\s", "", user_input["otp"])
            auth = QuboAuth(device_id=self._device_id, session=async_get_clientsession(self.hass))
            try:
                profiles = await auth.get_phone_otp_profiles(
                    self._phone,
                    otp,
                    isd_code=self._isd,
                    session_uuid=self._otp_session,
                    device_attribute=DEVICE_ATTRIBUTE,
                )
            except QuboAuthError:
                errors["base"] = "invalid_otp"
            except (QuboConnectionError, OSError):
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error checking the Qubo code")
                errors["base"] = "unknown"
            else:
                profiles = [p for p in profiles if isinstance(p, dict)]
                if not profiles:
                    errors["base"] = "invalid_otp"
                elif len(profiles) > 1:
                    self._profiles = profiles
                    return await self.async_step_profile()
                else:
                    return await self._async_finish_phone(profiles[0])
        return self.async_show_form(
            step_id="otp",
            data_schema=OTP_SCHEMA,
            errors=errors,
            description_placeholders={"phone": f"{self._isd} {self._phone}"},
        )

    async def async_step_profile(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick the account when one phone number has several."""
        if user_input is not None:
            return await self._async_finish_phone(self._profiles[int(user_input["account"])])
        options = {str(i): _profile_label(p) for i, p in enumerate(self._profiles)}
        return self.async_show_form(
            step_id="profile", data_schema=vol.Schema({vol.Required("account"): vol.In(options)})
        )

    async def _async_finish_phone(self, profile: dict[str, Any]) -> ConfigFlowResult:
        """Swap the one-hour OTP session for a lasting one and save the account."""
        session = async_get_clientsession(self.hass)
        auth = QuboAuth(device_id=self._device_id, session=session)
        try:
            tokens = auth.select_profile([profile])
            try:
                tokens = await auth.finalize_phone_login(profile, device_attribute=DEVICE_ATTRIBUTE)
            except QuboAuthError as err:
                _LOGGER.warning("Qubo did not turn the phone sign-in into a lasting one: %s", err)
            if not tokens.refresh_token:
                return self.async_abort(reason="no_refresh_token")
            devices = await QuboClient(auth, session=session).get_all_devices()
        except QuboAuthError as err:
            _LOGGER.warning("Qubo phone sign-in failed: %s", err)
            return self.async_abort(reason="sign_in_failed")
        except (QuboConnectionError, OSError):
            return self.async_abort(reason="cannot_connect")
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error finishing the Qubo phone sign-in")
            return self.async_abort(reason="unknown")

        data = {
            CONF_AUTH_METHOD: AUTH_PHONE,
            CONF_PHONE: self._phone,
            CONF_ISD_CODE: self._isd,
            CONF_DEVICE_ID: self._device_id,
            CONF_ACCESS_TOKEN: tokens.access_token,
            CONF_REFRESH_TOKEN: tokens.refresh_token,
            CONF_USER_UUID: tokens.user_uuid,
            CONF_EXPIRES_AT: tokens.expires_at,
        }
        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            if entry.unique_id and entry.unique_id != tokens.user_uuid:
                return self.async_abort(reason="wrong_account")
            return self.async_update_reload_and_abort(entry, data=data)
        await self.async_set_unique_id(tokens.user_uuid)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=f"Qubo ({self._isd} {self._phone})",
            data=data,
            description_placeholders={
                "devices": ", ".join(f"{d.info.name} ({d.info.model})" for d in devices)
            },
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        if entry_data.get(CONF_AUTH_METHOD) == AUTH_PHONE:
            self._phone = entry_data[CONF_PHONE]
            self._isd = entry_data.get(CONF_ISD_CODE) or DEFAULT_ISD_CODE
            self._device_id = entry_data[CONF_DEVICE_ID]
            return await self.async_step_reauth_phone()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_phone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Text a new code to the phone number the entry signs in with."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._async_send_otp()
            if not errors:
                return await self.async_step_otp()
        return self.async_show_form(
            step_id="reauth_phone",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"phone": f"{self._isd} {self._phone}"},
        )

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            try:
                await _validate(
                    self.hass, entry.data[CONF_EMAIL], user_input[CONF_PASSWORD], entry.data[CONF_DEVICE_ID]
                )
            except QuboAuthError:
                errors["base"] = "invalid_auth"
            except (QuboConnectionError, OSError):
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry, data={**entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            errors=errors,
        )


class QuboOptionsFlow(OptionsFlow):
    """Snapshot history settings."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_HISTORY_FOLDER] = user_input[CONF_HISTORY_FOLDER].strip()
            if not valid_folder(user_input[CONF_HISTORY_FOLDER]):
                errors[CONF_HISTORY_FOLDER] = "invalid_folder"
            else:
                return self.async_create_entry(data=user_input)
        o = {**self.config_entry.options, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required(CONF_HISTORY_ENABLED, default=o.get(CONF_HISTORY_ENABLED, DEFAULT_HISTORY_ENABLED)): bool,
                vol.Required(CONF_HISTORY_FOLDER, default=o.get(CONF_HISTORY_FOLDER, DEFAULT_HISTORY_FOLDER)): str,
                vol.Required(CONF_HISTORY_MAX_MB, default=o.get(CONF_HISTORY_MAX_MB, DEFAULT_HISTORY_MAX_MB)): vol.All(
                    vol.Coerce(int), vol.Range(min=10, max=100000)
                ),
                vol.Required(CONF_MOTION_SNAPSHOTS, default=o.get(CONF_MOTION_SNAPSHOTS, DEFAULT_MOTION_SNAPSHOTS)): bool,
                vol.Required(CONF_MOTION_COOLDOWN, default=o.get(CONF_MOTION_COOLDOWN, DEFAULT_MOTION_COOLDOWN)): vol.All(
                    vol.Coerce(int), vol.Range(min=10, max=3600)
                ),
                vol.Required(CONF_VIDEO_ENABLED, default=o.get(CONF_VIDEO_ENABLED, DEFAULT_VIDEO_ENABLED)): bool,
                vol.Required(CONF_VIDEO_SECONDS, default=o.get(CONF_VIDEO_SECONDS, DEFAULT_VIDEO_SECONDS)): vol.All(
                    vol.Coerce(int), vol.Range(min=5, max=60)
                ),
                vol.Required(CONF_VIDEO_MAX_MB, default=o.get(CONF_VIDEO_MAX_MB, DEFAULT_VIDEO_MAX_MB)): vol.All(
                    vol.Coerce(int), vol.Range(min=50, max=100000)
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
