"""Signing in from the config flow: email + password, and phone number + OTP."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry
from qubopy import QuboAuthError, QuboConnectionError

from custom_components.qubo_doorbell.config_flow import clean_isd, clean_phone
from custom_components.qubo_doorbell.const import DOMAIN

from .conftest import ISD, PHONE, USER_UUID, doorbell, phone_entry_data, tokens

AUTH = "custom_components.qubo_doorbell.config_flow.QuboAuth"
CLIENT = "custom_components.qubo_doorbell.config_flow.QuboClient"
SETUP = "custom_components.qubo_doorbell.async_setup_entry"
PROFILE = {"uuid": USER_UUID, "token": "short-otp-token", "email": "me@example.com"}


@pytest.mark.parametrize(
    ("raw", "isd", "expected"),
    [
        ("9876543210", "+91", "9876543210"),
        ("+91 98765 43210", "+91", "9876543210"),
        ("919876543210", "91", "9876543210"),
        ("09876543210", "+91", "9876543210"),
        ("98765-43210", "+91", "9876543210"),
        ("9123456789", "+91", "9123456789"),  # a number that starts with 91 keeps it
    ],
)
def test_clean_phone(raw: str, isd: str, expected: str) -> None:
    assert clean_phone(raw, clean_isd(isd)) == expected


def test_clean_isd() -> None:
    assert clean_isd("91") == "+91"
    assert clean_isd(" +1 ") == "+1"
    assert clean_isd("") == "+91"


async def _to_otp_step(hass: HomeAssistant, phone: str = "+91 98765 43210"):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["email", "phone"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "phone"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "phone"
    with patch(f"{AUTH}.request_phone_otp", AsyncMock(return_value={"uuid": "otp-session"})) as req:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"phone": phone, "isd_code": ISD}
        )
    req.assert_awaited_once()
    assert req.await_args.args[0] == PHONE
    assert req.await_args.kwargs["isd_code"] == ISD
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "otp"
    assert result["description_placeholders"] == {"phone": f"{ISD} {PHONE}"}
    return result


async def test_phone_sign_in_creates_entry(hass: HomeAssistant) -> None:
    result = await _to_otp_step(hass)
    with (
        patch(f"{AUTH}.get_phone_otp_profiles", AsyncMock(return_value=[PROFILE])) as verify,
        patch(f"{AUTH}.finalize_phone_login", AsyncMock(return_value=tokens())) as finalize,
        patch(f"{CLIENT}.get_all_devices", AsyncMock(return_value=[doorbell()])),
        patch(SETUP, return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "123 456"})

    assert verify.await_args.args[:2] == (PHONE, "123456")
    assert verify.await_args.kwargs["session_uuid"] == "otp-session"
    finalize.assert_awaited_once()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"Qubo ({ISD} {PHONE})"
    data = result["data"]
    assert data["auth_method"] == "phone"
    assert data["phone"] == PHONE and data["isd_code"] == ISD
    assert data["access_token"] == "long-access"
    assert data["refresh_token"] == "long-refresh"
    assert data["user_uuid"] == USER_UUID
    assert data["device_id"]
    assert "password" not in data
    assert result["result"].unique_id == USER_UUID


async def test_wrong_code_can_be_retyped(hass: HomeAssistant) -> None:
    result = await _to_otp_step(hass)
    with patch(f"{AUTH}.get_phone_otp_profiles", AsyncMock(side_effect=QuboAuthError("ERR_SM bad otp"))):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "000000"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "otp"
    assert result["errors"] == {"base": "invalid_otp"}

    with (
        patch(f"{AUTH}.get_phone_otp_profiles", AsyncMock(return_value=[PROFILE])),
        patch(f"{AUTH}.finalize_phone_login", AsyncMock(return_value=tokens())),
        patch(f"{CLIENT}.get_all_devices", AsyncMock(return_value=[doorbell()])),
        patch(SETUP, return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "123456"})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_no_lasting_sign_in_aborts(hass: HomeAssistant) -> None:
    """If Qubo will not swap the one-hour OTP session, do not save an entry that dies in an hour."""
    result = await _to_otp_step(hass)
    with (
        patch(f"{AUTH}.get_phone_otp_profiles", AsyncMock(return_value=[PROFILE])),
        patch(f"{AUTH}.finalize_phone_login", AsyncMock(side_effect=QuboAuthError("no"))),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "123456"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_refresh_token"


async def test_several_accounts_on_one_number(hass: HomeAssistant) -> None:
    result = await _to_otp_step(hass)
    other = {"uuid": "user-2", "token": "t2", "email": "other@example.com"}
    with patch(f"{AUTH}.get_phone_otp_profiles", AsyncMock(return_value=[other, PROFILE])):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "123456"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "profile"

    with (
        patch(f"{AUTH}.finalize_phone_login", AsyncMock(return_value=tokens())) as finalize,
        patch(f"{CLIENT}.get_all_devices", AsyncMock(return_value=[doorbell()])),
        patch(SETUP, return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"account": "1"})
    assert finalize.await_args.args[0] == PROFILE
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == USER_UUID


async def test_code_not_sent(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "phone"})
    with patch(f"{AUTH}.request_phone_otp", AsyncMock(side_effect=QuboAuthError("ERR_SM_002"))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"phone": PHONE, "isd_code": ISD}
        )
    assert result["step_id"] == "phone"
    assert result["errors"] == {"base": "otp_request_failed"}

    with patch(f"{AUTH}.request_phone_otp", AsyncMock(side_effect=QuboConnectionError("down"))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"phone": PHONE, "isd_code": ISD}
        )
    assert result["errors"] == {"base": "cannot_connect"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"phone": "12", "isd_code": ISD})
    assert result["errors"] == {"phone": "invalid_phone"}


async def test_same_account_twice_aborts(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=USER_UUID, data=phone_entry_data()).add_to_hass(hass)
    result = await _to_otp_step(hass)
    with (
        patch(f"{AUTH}.get_phone_otp_profiles", AsyncMock(return_value=[PROFILE])),
        patch(f"{AUTH}.finalize_phone_login", AsyncMock(return_value=tokens())),
        patch(f"{CLIENT}.get_all_devices", AsyncMock(return_value=[doorbell()])),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "123456"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_email_sign_in_still_works(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "email"})
    assert result["step_id"] == "email"
    with (
        patch(f"{AUTH}.login_with_email", AsyncMock(side_effect=QuboAuthError("ERR_SM_002 - Invalid user"))),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "me@example.com", "password": "pw"}
        )
    assert result["errors"] == {"base": "invalid_auth"}

    with (
        patch(f"{AUTH}.login_with_email", AsyncMock(return_value=tokens())) as login,
        patch(f"{CLIENT}.get_all_devices", AsyncMock(return_value=[doorbell()])),
        patch(SETUP, return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "me@example.com", "password": "pw"}
        )
    assert login.await_args.args[:2] == ("me@example.com", "pw")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["email"] == "me@example.com"
    assert result["data"]["password"] == "pw"
    assert "auth_method" not in result["data"]


async def test_phone_reauth_texts_a_new_code(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=USER_UUID, data=phone_entry_data())
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_phone"
    assert result["description_placeholders"]["phone"] == f"{ISD} {PHONE}"

    with patch(f"{AUTH}.request_phone_otp", AsyncMock(return_value={"uuid": "otp-2"})) as req:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert req.await_args.args[0] == PHONE
    assert result["step_id"] == "otp"

    with (
        patch(f"{AUTH}.get_phone_otp_profiles", AsyncMock(return_value=[PROFILE])),
        patch(f"{AUTH}.finalize_phone_login", AsyncMock(return_value=tokens("new-access", "new-refresh"))),
        patch(f"{CLIENT}.get_all_devices", AsyncMock(return_value=[doorbell()])),
        patch(SETUP, return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "654321"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["refresh_token"] == "new-refresh"
    assert entry.data["device_id"] == "dev-1"  # same session label in the Qubo app


async def test_phone_reauth_other_account_rejected(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=USER_UUID, data=phone_entry_data())
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    with patch(f"{AUTH}.request_phone_otp", AsyncMock(return_value={"uuid": "otp-2"})):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    with (
        patch(f"{AUTH}.get_phone_otp_profiles", AsyncMock(return_value=[{**PROFILE, "uuid": "user-9"}])),
        patch(f"{AUTH}.finalize_phone_login", AsyncMock(return_value=tokens(user="user-9"))),
        patch(f"{CLIENT}.get_all_devices", AsyncMock(return_value=[])),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"otp": "654321"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data["refresh_token"] == "entry-refresh"


async def test_email_reauth_still_asks_for_password(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=USER_UUID,
        data={"email": "me@example.com", "password": "old", "device_id": "dev-1"},
    )
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
