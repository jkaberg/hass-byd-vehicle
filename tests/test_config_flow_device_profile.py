"""The config flow logs in with the profile the entry uses (#202, #269)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pybyd import BydAuthenticationError
from pybyd.config import BydConfig, DeviceProfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.byd_vehicle import config_flow  # noqa: E402
from custom_components.byd_vehicle.const import (  # noqa: E402
    CONF_CLIMATE_DURATION,
    CONF_CONTROL_PIN,
    CONF_COUNTRY_CODE,
    CONF_DEBUG_DUMPS,
    CONF_DEVICE_PROFILE,
    CONF_INBOX_NOTIFICATIONS,
    CONF_MQTT_ENABLED,
)
from custom_components.byd_vehicle.device_fingerprint import (  # noqa: E402
    generate_device_profile,
)

_INPUT: dict[str, Any] = {
    "username": "someone@example.com",
    "password": "secret",
    CONF_CONTROL_PIN: "",
    CONF_COUNTRY_CODE: "Spain",
    CONF_CLIMATE_DURATION: "20 min",
    CONF_MQTT_ENABLED: True,
    CONF_INBOX_NOTIFICATIONS: False,
    CONF_DEBUG_DUMPS: False,
}


class _Client:
    """Records the config of every login, and rejects the first *rejects*."""

    configs: list[BydConfig] = []
    rejects = 0

    def __init__(self, config: BydConfig, session: Any = None) -> None:
        self._config = config

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    async def login(self) -> None:
        self.configs.append(self._config)
        if len(self.configs) <= self.rejects:
            raise BydAuthenticationError("Login failed: code=1033", code="1033")

    async def get_vehicles(self) -> list[Any]:
        return []


@pytest.fixture(autouse=True)
def _client() -> Any:
    _Client.configs = []
    _Client.rejects = 0
    with (
        patch.object(config_flow, "BydClient", _Client),
        patch.object(config_flow, "async_create_clientsession", MagicMock()),
    ):
        yield


def _flow() -> Any:
    async def run(func: Any, *args: Any) -> Any:
        return func(*args)

    flow = cast(Any, config_flow.BydVehicleConfigFlow())
    flow.hass = SimpleNamespace(
        config=SimpleNamespace(time_zone="Europe/Madrid"),
        async_add_executor_job=run,
        config_entries=SimpleNamespace(
            async_update_entry=MagicMock(), async_reload=AsyncMock()
        ),
    )
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = MagicMock()
    flow._abort_if_unique_id_mismatch = MagicMock()
    flow.async_create_entry = MagicMock(side_effect=lambda **kw: kw)
    flow.async_abort = MagicMock(side_effect=lambda **kw: kw)
    return flow


@pytest.mark.asyncio
async def test_setup_stores_the_profile_it_logged_in_with() -> None:
    result = await _flow().async_step_user(dict(_INPUT))

    used = _Client.configs[0].device
    assert used.imei != DeviceProfile().imei
    assert DeviceProfile(**result["data"][CONF_DEVICE_PROFILE]) == used


@pytest.mark.asyncio
async def test_retry_keeps_the_same_profile() -> None:
    _Client.rejects = 1
    flow = _flow()
    rejected = await flow.async_step_user(dict(_INPUT))
    assert rejected["errors"] == {"base": "invalid_auth"}
    await flow.async_step_user(dict(_INPUT))

    first, second = _Client.configs
    assert first.device == second.device


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["reauth", "reconfigure"])
async def test_existing_entry_uses_its_stored_profile(step: str) -> None:
    profile = generate_device_profile()
    entry = SimpleNamespace(
        data={CONF_DEVICE_PROFILE: profile}, options={}, entry_id="x"
    )
    flow = _flow()
    if step == "reauth":
        flow._reauth_entry = entry
        await flow.async_step_user(dict(_INPUT))
    else:
        flow._get_reconfigure_entry = lambda: entry
        await flow.async_step_reconfigure(dict(_INPUT))

    assert _Client.configs[0].device == DeviceProfile(**profile)
    updated = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert updated[CONF_DEVICE_PROFILE] == profile
