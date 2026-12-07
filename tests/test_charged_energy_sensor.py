"""Charged-energy sensor integrated from battery power while charging."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.byd_vehicle.sensor import (  # noqa: E402
    BydChargedEnergySensor,
)

T0 = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)


def _snap(
    minutes: float,
    gl: float | None,
    *,
    realtime_charging: bool = True,
    charging_endpoint: Any = None,
) -> SimpleNamespace:
    realtime = SimpleNamespace(
        timestamp=T0 + timedelta(minutes=minutes),
        gl=gl,
        is_charging=realtime_charging,
    )
    return SimpleNamespace(realtime=realtime, charging=charging_endpoint)


def _sensor() -> Any:
    entity: Any = object.__new__(BydChargedEnergySensor)
    entity.coordinator = SimpleNamespace(data=None)
    entity._total_kwh = 0.0
    entity._last_sample = None
    return entity


def _feed(entity: Any, *snapshots: SimpleNamespace) -> float:
    for snap in snapshots:
        entity.coordinator.data = snap
        entity._add_sample()
    return entity.native_value


def test_constant_power_for_one_hour() -> None:
    # 11 kW for 60 minutes, polled every 20 minutes.
    sensor = _sensor()
    value = _feed(sensor, *(_snap(m, 11000) for m in (0, 20, 40, 60)))
    assert value == pytest.approx(11.0)


def test_not_charging_adds_nothing() -> None:
    sensor = _sensor()
    snaps = (_snap(m, -5000, realtime_charging=False) for m in (0, 5, 10))
    assert _feed(sensor, *snaps) == 0.0


def test_start_and_stop_count_half_intervals() -> None:
    sensor = _sensor()
    value = _feed(
        sensor,
        _snap(0, 0, realtime_charging=False),
        _snap(30, 7000),
        _snap(60, 7000),
        _snap(90, 0, realtime_charging=False),
    )
    # 0.5 h ramp at 3.5 kW mean + 0.5 h at 7 kW + 0.5 h ramp at 3.5 kW.
    assert value == pytest.approx(1.75 + 3.5 + 1.75)


def test_repeated_payload_is_not_double_counted() -> None:
    sensor = _sensor()
    value = _feed(sensor, _snap(0, 6000), _snap(30, 6000), _snap(30, 6000))
    assert value == pytest.approx(3.0)


def test_long_gap_is_skipped() -> None:
    sensor = _sensor()
    value = _feed(sensor, _snap(0, 6000), _snap(120, 6000), _snap(150, 6000))
    assert value == pytest.approx(3.0)


def test_negative_gl_while_charging_counts_as_charging() -> None:
    sensor = _sensor()
    assert _feed(sensor, _snap(0, -4000), _snap(30, -4000)) == pytest.approx(2.0)


def test_charging_endpoint_state_and_power_fallback() -> None:
    # Realtime says chargingState=-1 and has no gl; the charging endpoint
    # reports charging at 7.4 kW.
    endpoint = SimpleNamespace(
        is_charging=True, charge_power=7.4, charge_power_unit="kW"
    )
    sensor = _sensor()
    value = _feed(
        sensor,
        _snap(0, None, realtime_charging=False, charging_endpoint=endpoint),
        _snap(30, None, realtime_charging=False, charging_endpoint=endpoint),
    )
    assert value == pytest.approx(3.7)


def test_unknown_power_breaks_the_chain() -> None:
    sensor = _sensor()
    value = _feed(sensor, _snap(0, 6000), _snap(10, None), _snap(20, 6000))
    assert value == 0.0


def test_restored_total_keeps_growing() -> None:
    sensor = _sensor()
    sensor._total_kwh = 1234.5
    assert _feed(sensor, _snap(0, 10000), _snap(6, 10000)) == pytest.approx(1235.5)


def test_entity_metadata() -> None:
    sensor = _sensor()
    assert sensor.state_class == "total_increasing"
    assert sensor.native_unit_of_measurement == "kWh"
    assert sensor.device_class == "energy"
