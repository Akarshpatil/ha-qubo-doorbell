"""Starting the integration: how each kind of account signs in."""
from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from qubopy import QuboAuthError

from custom_components.qubo_doorbell.const import DOMAIN

from .conftest import ISD, PHONE, USER_UUID, phone_entry_data, tokens

MOD = "custom_components.qubo_doorbell"
ACCOUNT = f"phone:{ISD}{PHONE}"


@pytest.fixture
def cloud(hass: HomeAssistant):
    """Stand in for the Qubo cloud: no devices, and an MQTT listener that connects."""
    import os

    os.makedirs(hass.config.path(".storage"), exist_ok=True)  # a real Home Assistant has this folder
    # The test config folder is shared between tests: start and end without a token cache
    cache = _cache_path(hass)
    if os.path.exists(cache):
        os.remove(cache)
    listener = MagicMock()
    listener.start = AsyncMock()
    listener.stop = AsyncMock()
    with (
        patch(f"{MOD}.PLATFORMS", []),
        patch(f"{MOD}.QuboClient.get_all_devices", AsyncMock(return_value=[])),
        patch(f"{MOD}.QuboMqttListener", return_value=listener),
    ):
        yield listener
    if os.path.exists(cache):
        os.remove(cache)


def _cache_path(hass: HomeAssistant) -> str:
    return hass.config.path(".storage", "qubo_p2p_cache.json")


def _read_cache(hass: HomeAssistant) -> dict:
    with open(_cache_path(hass)) as f:
        return json.load(f)


def _write_cache(hass: HomeAssistant, data: dict) -> None:
    import os

    os.makedirs(hass.config.path(".storage"), exist_ok=True)
    with open(_cache_path(hass), "w") as f:
        json.dump(data, f)


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_phone_entry_uses_fresh_tokens(hass: HomeAssistant, cloud) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=USER_UUID, data=phone_entry_data())
    with (
        patch(f"{MOD}.QuboAuth.refresh_session", AsyncMock()) as refresh,
        patch(f"{MOD}.QuboAuth.login_with_email", AsyncMock()) as login,
    ):
        await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    refresh.assert_not_awaited()
    login.assert_not_awaited()
    cache = await hass.async_add_executor_job(_read_cache, hass)
    assert cache["email"] == ACCOUNT
    assert cache["access_token"] == "entry-access"
    assert cache["refresh_token"] == "entry-refresh"


async def test_phone_entry_renews_expired_tokens(hass: HomeAssistant, cloud) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=USER_UUID, data=phone_entry_data(expires_at=time.time() - 60)
    )
    with (
        patch(f"{MOD}.QuboAuth.refresh_session", AsyncMock(return_value=tokens("renewed", "entry-refresh"))) as refresh,
        patch(f"{MOD}.QuboAuth.login_with_email", AsyncMock()) as login,
    ):
        await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    refresh.assert_awaited()
    login.assert_not_awaited()
    cache = await hass.async_add_executor_job(_read_cache, hass)
    assert cache["access_token"] == "renewed"
    assert cache["email"] == ACCOUNT


async def test_phone_entry_prefers_newer_cached_refresh_token(hass: HomeAssistant, cloud) -> None:
    """Refreshes are saved to the cache; after a restart the cache's tokens win over the entry's."""
    await hass.async_add_executor_job(
        _write_cache, hass,
        {"email": ACCOUNT, "access_token": "cached-access", "refresh_token": "cached-refresh",
         "user_uuid": USER_UUID, "expires_at": time.time() + 3600},
    )
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=USER_UUID, data=phone_entry_data(expires_at=time.time() - 60)
    )
    with patch(f"{MOD}.QuboAuth.refresh_session", AsyncMock()) as refresh:
        await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    refresh.assert_not_awaited()
    cache = await hass.async_add_executor_job(_read_cache, hass)
    assert cache["refresh_token"] == "cached-refresh"


async def test_phone_entry_ignores_another_accounts_cache(hass: HomeAssistant, cloud) -> None:
    await hass.async_add_executor_job(
        _write_cache, hass,
        {"email": "someone@else.com", "access_token": "their-access", "refresh_token": "their-refresh",
         "user_uuid": "user-9", "expires_at": time.time() + 3600, "unit_uuid": "their-unit"},
    )
    entry = MockConfigEntry(domain=DOMAIN, unique_id=USER_UUID, data=phone_entry_data())
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    cache = await hass.async_add_executor_job(_read_cache, hass)
    assert cache["email"] == ACCOUNT
    assert cache["access_token"] == "entry-access"
    assert "unit_uuid" not in cache


async def test_phone_entry_asks_for_a_new_code_when_sign_in_runs_out(hass: HomeAssistant, cloud) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=USER_UUID, data=phone_entry_data(expires_at=time.time() - 60)
    )
    with patch(
        f"{MOD}.QuboAuth.refresh_session",
        AsyncMock(side_effect=QuboAuthError("Session refresh rejected: refresh token expired")),
    ):
        await _setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
    assert flows[0]["step_id"] == "reauth_phone"


async def test_email_entry_still_logs_in_with_password(hass: HomeAssistant, cloud) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=USER_UUID,
        data={"email": "me@example.com", "password": "pw", "device_id": "dev-1"},
    )
    with patch(f"{MOD}.QuboAuth.login_with_email", AsyncMock(return_value=tokens())) as login:
        await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert login.await_args.args[:2] == ("me@example.com", "pw")
    cache = await hass.async_add_executor_job(_read_cache, hass)
    assert cache["email"] == "me@example.com"
