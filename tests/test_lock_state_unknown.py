"""Lock entity reports unknown, not a stale remembered state, without a reading."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pybyd.models.realtime import VehicleRealtimeData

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
