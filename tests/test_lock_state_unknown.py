"""Lock entity and locked binary sensor report unknown, not a stale state."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pybyd.models.realtime import VehicleRealtimeData

from custom_components.byd_vehicle.binary_sensor import (
    BINARY_SENSOR_DESCRIPTIONS,
    BydBinarySensor,
)
from custom_components.byd_vehicle.lock import BydLock

_DOORS = (
    "leftFrontDoorLock",
    "rightFrontDoorLock",
    "leftRearDoorLock",
    "rightRearDoorLock",
)


def _realtime(lock_state: int) -> VehicleRealtimeData:
    """1 = unlocked, 2 = locked, 0 = unknown (parked / asleep)."""
    data = {door: lock_state for door in _DOORS}
    return VehicleRealtimeData.model_validate(data)


def _lock(restored: bool | None = None) -> BydLock:
    entity = BydLock.__new__(BydLock)
    entity._restored_is_locked = restored  # as set by async_added_to_hass
    entity._get_realtime = lambda: None  # type: ignore[method-assign]
    return entity


def _feed(entity: BydLock, realtime: Any) -> bool | None:
    entity._get_realtime = lambda: realtime  # type: ignore[method-assign]
    return entity.is_locked


@pytest.mark.parametrize(("state", "locked"), [(2, True), (1, False)])
def test_real_readings_pass_through(state: int, locked: bool) -> None:
    assert _feed(_lock(), _realtime(state)) is locked
    assert _feed(_lock(restored=not locked), _realtime(state)) is locked


@pytest.mark.parametrize("state", [2, 1])
def test_unknown_after_real_reading_is_unknown(state: int) -> None:
    entity = _lock()
    assert _feed(entity, _realtime(state)) is not None
    assert _feed(entity, _realtime(0)) is None


@pytest.mark.parametrize("restored", [True, False])
def test_restored_state_bridges_until_realtime_arrives(restored: bool) -> None:
    entity = _lock(restored=restored)
    assert entity.is_locked is restored
    assert _feed(entity, _realtime(0)) is None
    # Restored value is not resurrected if the snapshot drops out again.
    assert _feed(entity, None) is None


def test_no_data_at_all_is_unknown() -> None:
    assert _lock().is_locked is None


def _sensor(key: str, realtime: Any, last_is_on: bool | None) -> BydBinarySensor:
    sensor = BydBinarySensor.__new__(BydBinarySensor)
    sensor.entity_description = next(
        d for d in BINARY_SENSOR_DESCRIPTIONS if d.key == key
    )
    sensor._last_is_on = last_is_on  # restored, or the last real reading

    def _source(_name: str) -> Any:
        return realtime

    sensor._get_source_obj = _source  # type: ignore[method-assign,assignment]
    return sensor


@pytest.mark.parametrize(("state", "problem"), [(2, False), (1, True)])
def test_binary_sensor_real_readings_pass_through(state: int, problem: bool) -> None:
    assert _sensor("is_locked", _realtime(state), not problem).is_on is problem


@pytest.mark.parametrize("last_is_on", [True, False])
def test_binary_sensor_unknown_after_real_reading_is_unknown(
    last_is_on: bool,
) -> None:
    assert _sensor("is_locked", _realtime(0), last_is_on).is_on is None


@pytest.mark.parametrize("restored", [True, False])
def test_binary_sensor_restored_state_bridges_until_realtime(restored: bool) -> None:
    assert _sensor("is_locked", None, restored).is_on is restored


def test_other_binary_sensors_keep_last_known_value() -> None:
    realtime = SimpleNamespace(is_any_window_open=None)
    assert _sensor("is_any_window_open", realtime, True).is_on is True
