"""Fixtures for the Qubo Doorbell tests."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from qubopy.models import TokenPayload

pytest_plugins = "pytest_homeassistant_custom_component"

PHONE = "9876543210"
ISD = "+91"
USER_UUID = "user-1"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load the integration from custom_components/."""
    yield


def tokens(access: str = "long-access", refresh: str | None = "long-refresh", *, user: str = USER_UUID,
           expires_in: float = 3600) -> TokenPayload:
    return TokenPayload(
        access_token=access, refresh_token=refresh, user_uuid=user, expires_at=time.time() + expires_in
    )


def doorbell(name: str = "Front door", model: str = "HCD01") -> SimpleNamespace:
    return SimpleNamespace(info=SimpleNamespace(name=name, model=model))


def phone_entry_data(**overrides) -> dict:
    data = {
        "auth_method": "phone",
        "phone": PHONE,
        "isd_code": ISD,
        "device_id": "dev-1",
        "access_token": "entry-access",
        "refresh_token": "entry-refresh",
        "user_uuid": USER_UUID,
        "expires_at": time.time() + 3600,
    }
    data.update(overrides)
    return data
