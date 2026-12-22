"""Climate entity and car-on switch report unknown, not "off", without a reading."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from homeassistant.components.climate.const import HVACMode
from pybyd.models.hvac import HvacStatus
from pybyd.models.realtime import VehicleRealtimeData

from custom_components.byd_vehicle.climate import BydClimate
from custom_components.byd_vehicle.switch import BydCarOnSwitch


def _hvac(status: Any) -> HvacStatus:
    return HvacStatus.model_validate({"status": status})


def _realtime(air_run_state: int | None) -> VehicleRealtimeData:
    return VehicleRealtimeData.model_validate({"airRunState": air_run_state})


def _wire(entity: Any, hvac: Any, realtime: Any) -> Any:
    entity._get_hvac_status = lambda: hvac
    entity._get_realtime = lambda: realtime
    return entity


class _Climate(BydClimate):
    @property
    def _temp_range(self) -> tuple[float, float]:
        return (15.0, 31.0)


def _climate(hvac: Any, realtime: Any) -> BydClimate:
    return _wire(_Climate.__new__(_Climate), hvac, realtime)


def _switch(hvac: Any, realtime: Any) -> BydCarOnSwitch:
    return _wire(BydCarOnSwitch.__new__(BydCarOnSwitch), hvac, realtime)


@pytest.mark.parametrize(
    ("hvac", "realtime"),
    [
        (None, None),
        (_hvac(None), None),
        (_hvac(0), _realtime(None)),  # status 0 seen on real cars (pyBYD #20)
        (_hvac(-1), _realtime(None)),
        (_hvac(None), _realtime(0)),
    ],
)
def test_no_reading_is_unknown(hvac: Any, realtime: Any) -> None:
    climate = _climate(hvac, realtime)
    assert climate.hvac_mode is None
    assert climate.assumed_state is True
    assert _switch(hvac, realtime).is_on is None


def test_real_status_maps_as_before() -> None:
    assert _climate(_hvac(1), None).hvac_mode == HVACMode.HEAT_COOL
    assert _climate(_hvac(2), None).hvac_mode == HVACMode.OFF
    assert _switch(_hvac(1), None).is_on is True
    assert _switch(_hvac(2), None).is_on is False
    assert _climate(_hvac(2), None).assumed_state is False


def test_hvac_status_wins_over_realtime() -> None:
    assert _climate(_hvac(2), _realtime(1)).hvac_mode == HVACMode.OFF


def test_falls_back_to_realtime_when_hvac_has_no_status() -> None:
    assert _climate(None, _realtime(1)).hvac_mode == HVACMode.HEAT_COOL
    assert _climate(_hvac(0), _realtime(2)).hvac_mode == HVACMode.OFF
    assert _switch(_hvac(-1), _realtime(1)).is_on is True


@pytest.mark.asyncio
async def test_set_temperature_does_not_start_climate_when_unknown() -> None:
    climate = _climate(None, None)
    climate._ensure_action_allowed = MagicMock()  # type: ignore[method-assign]
    climate._execute_car_command = AsyncMock()  # type: ignore[method-assign]
    climate.async_write_ha_state = MagicMock()
    climate.coordinator = SimpleNamespace(car=object())
    await climate.async_set_temperature(temperature=21)
    climate._execute_car_command.assert_not_called()


def _off_climate() -> Any:
    climate = _climate(_hvac(2), None)
    climate._pending_temperature = None
    climate._pending_fan_level = None
    climate._climate_duration = 10
    climate._ensure_action_allowed = MagicMock()  # type: ignore[method-assign]
    climate._execute_car_command = AsyncMock()  # type: ignore[method-assign]
    climate.async_write_ha_state = MagicMock()
    car = MagicMock()
    climate.coordinator = SimpleNamespace(
        car=car,
        climate_fresh_air=False,
        climate_wind_mode=None,
        climate_compressor=None,
    )
    return climate


@pytest.mark.asyncio
async def test_set_temperature_while_off_is_kept_and_shown() -> None:
    climate = _off_climate()
    await climate.async_set_temperature(temperature=24)
    climate._execute_car_command.assert_not_called()
    climate.async_write_ha_state.assert_called_once()
    assert climate.target_temperature == 24.0


@pytest.mark.asyncio
async def test_pending_temperature_is_used_on_start_then_cleared() -> None:
    climate = _off_climate()
    await climate.async_set_temperature(temperature=24)
    await climate.async_set_hvac_mode(HVACMode.HEAT_COOL)
    assert climate.coordinator.car.hvac.start.call_args.kwargs["temperature"] == 24.0
    assert climate._pending_temperature is None
