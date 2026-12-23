"""The last realtime and GPS readings survive a restart."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pybyd import VehicleSnapshot
from pybyd.models.gps import GpsInfo
from pybyd.models.realtime import VehicleRealtimeData
from pybyd.models.vehicle import Vehicle

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import custom_components.byd_vehicle.last_readings as module  # noqa: E402
from custom_components.byd_vehicle.binary_sensor import (  # noqa: E402
    BINARY_SENSOR_DESCRIPTIONS,
    BydBinarySensor,
)
from custom_components.byd_vehicle.coordinator import (  # noqa: E402
    BydDataUpdateCoordinator,
    BydGpsUpdateCoordinator,
)
from custom_components.byd_vehicle.device_tracker import (  # noqa: E402
    BydDeviceTracker,
)
from custom_components.byd_vehicle.entity import BydVehicleEntity  # noqa: E402
from custom_components.byd_vehicle.last_readings import LastReadings  # noqa: E402
from custom_components.byd_vehicle.sensor import (  # noqa: E402
    SENSOR_DESCRIPTIONS,
    BydSensor,
)

VIN = "TESTVIN0000000001"
REALTIME = {
    "onlineState": 1,
    "elecPercent": 48,
    "enduranceMileage": 169,
    "totalMileage": 71927,
    "leftFrontDoor": 0,
    "epb": 1,
    "energyConsumption": "19.5",
    "time": 1798062930,
}
GPS = {"latitude": 1.5, "longitude": 2.5, "gpsTimeStamp": 1798062900}


class FakeStore:
    """In-memory Store; the class-level dict plays the disk."""

    disk: dict[str, str] = {}

    def __init__(self, _hass: Any, _version: int, key: str, **_kw: Any) -> None:
        self.key = key
        self.delayed: list[Any] = []

    async def async_load(self) -> Any:
        raw = self.disk.get(self.key)
        return json.loads(raw) if raw is not None else None

    async def async_save(self, data: Any) -> None:
        self.disk[self.key] = json.dumps(data)

    def async_delay_save(self, data_func: Any, _delay: float) -> None:
        self.delayed.append(data_func)

    async def async_remove(self) -> None:
        self.disk.pop(self.key, None)


@pytest.fixture(autouse=True)
def _fake_store(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeStore.disk = {}
    monkeypatch.setattr(module, "Store", FakeStore)


def _snapshot(realtime: bool = True, gps: bool = True) -> VehicleSnapshot:
    return VehicleSnapshot(
        vehicle=Vehicle.model_validate({"vin": VIN}),
        realtime=VehicleRealtimeData.model_validate(REALTIME) if realtime else None,
        gps=GpsInfo.model_validate(GPS) if gps else None,
    )


def _readings() -> LastReadings:
    return LastReadings(None, "entry")  # type: ignore[arg-type]


def _restarted() -> LastReadings:
    async def run() -> LastReadings:
        before = _readings()
        before.async_update(VIN, _snapshot())
        await before.async_flush()
        after = _readings()
        await after.async_load()
        return after

    return asyncio.run(run())


def _coordinator(
    last_readings: LastReadings | None, data: Any, cls: Any = BydDataUpdateCoordinator
) -> Any:
    coordinator: Any = object.__new__(cls)
    coordinator._vin = VIN
    coordinator.data = data
    coordinator.last_update_success = True
    coordinator.last_readings = last_readings
    return coordinator


def _entity(cls: Any, descriptions: Any, key: str, coordinator: Any) -> Any:
    description = next(d for d in descriptions if d.key == key)
    return cls(coordinator, VIN, SimpleNamespace(), description)


def test_reading_is_identical_after_restart() -> None:
    before = _snapshot()
    after = _restarted().fill(VIN, _snapshot(realtime=False, gps=False))

    assert after is not None
    assert after.realtime == before.realtime
    assert after.gps == before.gps


def test_sensors_show_last_reading_while_asleep() -> None:
    asleep = _snapshot(realtime=False, gps=False)
    coordinator = _coordinator(_restarted(), asleep)

    for key, value in {"elec_percent": 48, "total_mileage": 71927, "epb": 1}.items():
        sensor = _entity(BydSensor, SENSOR_DESCRIPTIONS, key, coordinator)
        assert sensor.available, key
        assert sensor.native_value == value, key

    updated = _entity(BydSensor, SENSOR_DESCRIPTIONS, "last_updated", coordinator)
    assert updated.native_value.timestamp() == REALTIME["time"]


def test_gps_sensor_works_on_the_gps_coordinator() -> None:
    coordinator = _coordinator(
        _restarted(), _snapshot(realtime=False, gps=False), BydGpsUpdateCoordinator
    )

    sensor = _entity(BydSensor, SENSOR_DESCRIPTIONS, "gps_last_updated", coordinator)

    assert sensor.available
    assert sensor.native_value.timestamp() == GPS["gpsTimeStamp"]


def test_without_saved_reading_sensors_stay_unavailable() -> None:
    coordinator = _coordinator(_readings(), _snapshot(realtime=False, gps=False))

    sensor = _entity(BydSensor, SENSOR_DESCRIPTIONS, "elec_percent", coordinator)

    assert not sensor.available


def test_live_reading_wins() -> None:
    live = _snapshot()
    object.__setattr__(
        live,
        "realtime",
        VehicleRealtimeData.model_validate({**REALTIME, "elecPercent": 80}),
    )
    coordinator = _coordinator(_restarted(), live)

    sensor = _entity(BydSensor, SENSOR_DESCRIPTIONS, "elec_percent", coordinator)

    assert sensor.native_value == 80


def test_online_is_not_taken_from_a_saved_reading() -> None:
    coordinator = _coordinator(_restarted(), _snapshot(realtime=False, gps=False))

    online = _entity(
        BydBinarySensor, BINARY_SENSOR_DESCRIPTIONS, "is_online", coordinator
    )

    assert not online.available


def test_other_entities_do_not_see_the_saved_reading() -> None:
    entity: Any = object.__new__(BydVehicleEntity)
    entity.coordinator = _coordinator(
        _restarted(), _snapshot(realtime=False, gps=False)
    )

    assert entity._get_realtime() is None
    assert not entity._is_vehicle_on()


def test_tracker_shows_last_position() -> None:
    coordinator = _coordinator(
        _restarted(), _snapshot(realtime=False, gps=False), BydGpsUpdateCoordinator
    )

    tracker = BydDeviceTracker(coordinator, VIN, SimpleNamespace())

    assert tracker.available
    assert (tracker.latitude, tracker.longitude) == (1.5, 2.5)


def test_gps_without_position_keeps_the_last_one() -> None:
    readings = _restarted()
    empty = _snapshot(realtime=False)
    object.__setattr__(empty, "gps", GpsInfo.model_validate({"speed": 0}))
    readings.async_update(VIN, empty)

    filled = readings.fill(VIN, _snapshot(realtime=False, gps=False))

    assert filled is not None and filled.gps is not None
    assert filled.gps.latitude == 1.5


def test_pushes_do_not_postpone_the_save() -> None:
    readings = _readings()
    for _ in range(3):
        readings.async_update(VIN, _snapshot())

    store: Any = readings._store
    assert len(store.delayed) == 1

    store.delayed[0]()
    readings.async_update(VIN, _snapshot())
    assert len(store.delayed) == 2


def test_unreadable_file_is_ignored() -> None:
    key = f"{module.DOMAIN}_last_readings_entry"
    FakeStore.disk[key] = json.dumps(
        {VIN: {"realtime": {"elec_percent": "x"}}, "other": None}
    )
    readings = _readings()

    asyncio.run(readings.async_load())

    empty = _snapshot(realtime=False, gps=False)
    assert readings.fill(VIN, empty) is empty


def test_removing_the_entry_deletes_the_file() -> None:
    _restarted()
    assert FakeStore.disk

    asyncio.run(module.async_remove_last_readings(None, "entry"))  # type: ignore[arg-type]

    assert not FakeStore.disk
