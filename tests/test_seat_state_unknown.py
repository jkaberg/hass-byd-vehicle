"""Seat heat/vent selects report unknown, not "off", when the car sent no reading."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pybyd.models.realtime import SeatHeatVentState

from custom_components.byd_vehicle.select import (
    SEAT_CLIMATE_DESCRIPTIONS,
    BydSeatClimateSelect,
    _seat_status_to_option,
)

_DESC = next(d for d in SEAT_CLIMATE_DESCRIPTIONS if d.key == "driver_seat_ventilation")
_ATTR = _DESC.hvac_attr


def _select(hvac: Any, realtime: Any) -> BydSeatClimateSelect:
    entity = BydSeatClimateSelect.__new__(BydSeatClimateSelect)
    entity.entity_description = _DESC
    entity._get_hvac_status = lambda: hvac  # type: ignore[method-assign]
    entity._get_realtime = lambda: realtime  # type: ignore[method-assign]
    return entity


def _src(value: Any) -> SimpleNamespace:
    return SimpleNamespace(**{_ATTR: value})


def test_missing_values_map_to_none() -> None:
    for value in (None, 0, -1, SeatHeatVentState.NO_DATA, "garbage", 99):
        assert _seat_status_to_option(value) is None, value


def test_real_values_map_to_options() -> None:
    assert _seat_status_to_option(1) == "off"
    assert _seat_status_to_option(SeatHeatVentState.LOW) == "low"
    assert _seat_status_to_option(3) == "high"


def test_no_reading_anywhere_is_unknown() -> None:
    assert _select(None, None).current_option is None
    assert _select(_src(0), _src(None)).current_option is None


def test_hvac_reading_wins() -> None:
    assert _select(_src(3), _src(1)).current_option == "high"


def test_falls_back_to_realtime_when_hvac_has_no_data() -> None:
    assert _select(_src(0), _src(2)).current_option == "low"
    assert _select(None, _src(1)).current_option == "off"
