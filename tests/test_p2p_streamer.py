"""The standalone P2P streamer reads the Home Assistant entry, including phone-OTP ones."""
from __future__ import annotations

import json
import os
import time
from unittest.mock import AsyncMock, patch

import pytest
from qubopy import QuboAuthError

from custom_components.qubo_doorbell import p2p_streamer
from custom_components.qubo_doorbell.p2p_streamer import QuboP2PStreamer, auto_load_credentials

from .conftest import ISD, PHONE, phone_entry_data


def _ha_config(tmp_path, entry_data: dict, model: str = "HCD01") -> str:
    storage = tmp_path / ".storage"
    storage.mkdir()
    (storage / "core.config_entries").write_text(json.dumps(
        {"data": {"entries": [{"domain": "qubo_doorbell", "data": entry_data}]}}
    ))
    (storage / "core.device_registry").write_text(json.dumps(
        {"data": {"devices": [{"model": model, "identifiers": [["qubo_doorbell", "bell-uuid"]]}]}}
    ))
    return str(tmp_path)


def test_auto_load_phone_entry(tmp_path) -> None:
    creds = auto_load_credentials(_ha_config(tmp_path, phone_entry_data()))
    assert creds["email"] == f"phone:{ISD}{PHONE}"
    assert creds["password"] is None
    assert creds["seed_tokens"]["refresh_token"] == "entry-refresh"
    assert creds["device_id"] == "dev-1"
    assert creds["device_uuid"] == "bell-uuid"  # an HCD01 is found, not only the HCD04 Pro


def test_auto_load_email_entry(tmp_path) -> None:
    creds = auto_load_credentials(
        _ha_config(tmp_path, {"email": "me@example.com", "password": "pw", "device_id": "dev-1"},
                   model="Video Doorbell Pro (HCD04C)")
    )
    assert creds["email"] == "me@example.com"
    assert creds["password"] == "pw"
    assert creds["seed_tokens"] is None
    assert creds["device_uuid"] == "bell-uuid"


async def test_phone_streamer_renews_from_entry_tokens_and_never_tries_a_password(tmp_path) -> None:
    cfg = _ha_config(tmp_path, phone_entry_data())
    seed = {"access_token": "entry-access", "refresh_token": "entry-refresh",
            "user_uuid": "user-1", "expires_at": time.time() - 60}
    streamer = QuboP2PStreamer(
        email=f"phone:{ISD}{PHONE}", password=None, device_id="dev-1",
        local_ip="127.0.0.1", local_port=0, config_dir=cfg, seed_tokens=seed,
    )
    with (
        patch.object(p2p_streamer.socket, "socket"),  # no real UDP port in tests
        patch.object(p2p_streamer.QuboAuth, "refresh_session",
                     AsyncMock(side_effect=QuboAuthError("rejected"))) as refresh,
        patch.object(p2p_streamer.QuboAuth, "login_with_email", AsyncMock()) as login,
        pytest.raises(RuntimeError, match="signs in by phone"),
    ):
        await streamer.run()
    refresh.assert_awaited()
    login.assert_not_awaited()
    await streamer.stop()
    assert not os.path.exists(os.path.join(cfg, ".storage", "qubo_p2p_cache.json"))
