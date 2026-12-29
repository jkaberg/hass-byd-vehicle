"""The fresh-air switch is live while climate is running (#267)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.restore_state import RestoredExtraData
from pybyd.models.hvac import HvacStatus

from custom_components.byd_vehicle.switch import BydClimateFreshAirSwitch


def _switch(setting: bool = False, **hvac: Any) -> Any:
    switch: Any = BydClimateFreshAirSwitch.__new__(BydClimateFreshAirSwitch)
    status = HvacStatus.model_validate(hvac)
    switch._get_hvac_status = lambda: status
    switch._get_realtime = lambda: None
    switch._climate_duration = 15
    switch._execute_car_command = AsyncMock()
    switch.async_write_ha_state = MagicMock()
    car = MagicMock()
    car.hvac.temp_range = (15.0, 31.0)
    switch.coordinator = SimpleNamespace(
        car=car, climate_fresh_air=setting, has_operation_pin=True
    )
    return switch


@pytest.mark.parametrize(
    ("setting", "hvac", "expected"),
    [
        (False, {"status": 1, "cycleChoice": 1}, True),
        (True, {"status": 1, "cycleChoice": 2}, False),
        (True, {"status": 1, "cycleChoice": 0}, True),  # not reported
        (True, {"status": 2, "cycleChoice": 2}, True),  # off: next start
        (False, {"status": 2, "cycleChoice": 1}, False),
    ],
)
def test_shows_the_car_while_running(
    setting: bool, hvac: dict[str, int], expected: bool
) -> None:
    assert _switch(setting, **hvac).is_on is expected


@pytest.mark.asyncio
async def test_toggle_while_running_is_sent_to_the_car() -> None:
    switch = _switch(status=1, cycleChoice=2, mainSettingTempNew=24)
    await switch.async_turn_on()
    switch.coordinator.car.hvac.start.assert_called_once_with(
        temperature=24.0, duration=15, cycle_mode=1
    )
    switch._execute_car_command.assert_awaited_once()
    assert switch.coordinator.climate_fresh_air is True
    await switch.async_turn_off()
    assert switch.coordinator.car.hvac.start.call_args.kwargs["cycle_mode"] == 2


@pytest.mark.asyncio
async def test_toggle_while_off_only_stores_the_setting() -> None:
    switch = _switch(status=2, cycleChoice=2)
    await switch.async_turn_on()
    switch.coordinator.car.hvac.start.assert_not_called()
    assert switch.is_on is True


@pytest.mark.asyncio
async def test_rejected_command_keeps_the_setting() -> None:
    switch = _switch(status=1, cycleChoice=2, mainSettingTempNew=22)
    switch._execute_car_command.side_effect = HomeAssistantError("rejected")
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    assert switch.coordinator.climate_fresh_air is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "state", "expected"),
    [
        ({"fresh_air": False}, "on", False),  # the car ran fresh air at shutdown
        (None, "on", True),  # saved by an older version
        (None, None, False),
    ],
)
async def test_restores_the_setting(
    extra: dict[str, bool] | None, state: str | None, expected: bool
) -> None:
    switch = _switch()
    switch.coordinator_context = None
    switch.coordinator.async_add_listener = MagicMock()
    switch.async_on_remove = MagicMock()
    switch.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData(extra) if extra is not None else None
    )
    switch.async_get_last_state = AsyncMock(
        return_value=SimpleNamespace(state=state) if state is not None else None
    )
    await switch.async_added_to_hass()
    assert switch.coordinator.climate_fresh_air is expected
