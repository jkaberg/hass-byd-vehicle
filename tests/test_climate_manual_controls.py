"""Airflow and compressor controls for manual A/C (#268)."""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from homeassistant.components.climate.const import HVACMode
from pybyd._capabilities.hvac import HvacCapability
from pybyd.models.hvac import HvacStatus

from custom_components.byd_vehicle.climate import BydClimate
from custom_components.byd_vehicle.select import BydClimateAirflowSelect
from custom_components.byd_vehicle.switch import BydClimateCompressorSwitch


def _coordinator() -> Any:
    car = MagicMock()
    car.hvac.temp_range = (15.0, 31.0)
    return SimpleNamespace(
        car=car,
        climate_fresh_air=False,
        climate_wind_mode=None,
        climate_compressor=None,
        has_operation_pin=True,
        has_pin_configured=True,
    )


def _entity(cls: Any, coordinator: Any, **hvac: Any) -> Any:
    entity: Any = cls.__new__(cls)
    status = HvacStatus.model_validate(hvac)
    entity._get_hvac_status = lambda: status
    entity._get_realtime = lambda: None
    entity._climate_duration = 15
    entity._execute_car_command = AsyncMock()
    entity.async_write_ha_state = MagicMock()
    entity.coordinator = coordinator
    return entity


def test_pinned_pybyd_has_the_controls() -> None:
    params = inspect.signature(HvacCapability.start).parameters
    assert {"wind_mode", "compressor"} <= set(params)


@pytest.mark.parametrize("cls", [BydClimateAirflowSelect, BydClimateCompressorSwitch])
def test_disabled_by_default(cls: Any) -> None:
    assert _entity(cls, _coordinator()).entity_registry_enabled_default is False


def test_shows_the_car_while_running() -> None:
    hvac = {"status": 1, "windMode": 4, "acSwitch": 1}
    coordinator = _coordinator()
    airflow = _entity(BydClimateAirflowSelect, coordinator, **hvac)
    assert airflow.current_option == "foot_defrost"
    assert _entity(BydClimateCompressorSwitch, coordinator, **hvac).is_on is False


@pytest.mark.asyncio
async def test_change_while_running_is_sent_to_the_car() -> None:
    hvac = {"status": 1, "windMode": 2, "acSwitch": 2, "mainSettingTempNew": 24}
    coordinator = _coordinator()
    start = coordinator.car.hvac.start
    airflow = _entity(BydClimateAirflowSelect, coordinator, **hvac)
    await airflow.async_select_option("defrost")
    start.assert_called_with(temperature=24.0, duration=15, wind_mode=5)
    compressor = _entity(BydClimateCompressorSwitch, coordinator, **hvac)
    await compressor.async_turn_off()
    start.assert_called_with(temperature=24.0, duration=15, compressor=False)
    assert coordinator.climate_wind_mode is None
    assert coordinator.climate_compressor is None


@pytest.mark.asyncio
async def test_choice_while_off_is_used_once() -> None:
    coordinator = _coordinator()
    start = coordinator.car.hvac.start
    airflow = _entity(BydClimateAirflowSelect, coordinator, status=2)
    compressor = _entity(BydClimateCompressorSwitch, coordinator, status=2)
    climate = _entity(BydClimate, coordinator, status=2)
    climate._pending_temperature = None
    climate._pending_fan_level = None

    assert airflow.current_option is None
    assert compressor.is_on is True
    await airflow.async_select_option("foot")
    await compressor.async_turn_off()
    start.assert_not_called()
    assert airflow.current_option == "foot"
    assert compressor.is_on is False

    await climate.async_set_hvac_mode(HVACMode.HEAT_COOL)
    assert start.call_args.kwargs["wind_mode"] == 3
    assert start.call_args.kwargs["compressor"] is False

    await climate.async_set_hvac_mode(HVACMode.HEAT_COOL)
    assert "wind_mode" not in start.call_args.kwargs
    assert "compressor" not in start.call_args.kwargs
