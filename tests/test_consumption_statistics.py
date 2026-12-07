"""The 7-day consumption graphs are saved as long-term statistics.

Needs Home Assistant and pyBYD installed. Run from the repository root with
``python -m pytest tests``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import statistics as recorder_statistics
from homeassistant.components.recorder.statistics import valid_statistic_id
from homeassistant.util import dt as dt_util
from pybyd.models.energy import EnergyConsumption

from custom_components.byd_vehicle.statistics import (
    async_import_consumption_history,
    daily_rows,
)

BERLIN = ZoneInfo("Europe/Berlin")
VIN = "LGXCE4CB0S0000001"


def _energy(self_values: list[Any], model_values: list[Any], ts: int) -> Any:
    return EnergyConsumption.model_validate(
        {
            "selfGraph": {
                "energyConsumption": self_values,
                "energyConsumptionUnit": "kW·h/100km",
            },
            "autoModelGraph": {
                "energyConsumption": model_values,
                "energyConsumptionUnit": "kW·h/100km",
            },
            "time": ts,
        }
    )


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict, list[dict]]]:
    calls: list[tuple[dict, list[dict]]] = []
    monkeypatch.setattr(
        recorder_statistics,
        "async_add_external_statistics",
        lambda hass, metadata, stats: calls.append((metadata, list(stats))),
    )
    monkeypatch.setattr(dt_util, "get_default_time_zone", lambda: BERLIN)
    return calls


def _hass(with_recorder: bool = True) -> Any:
    components = {"recorder"} if with_recorder else set()
    return SimpleNamespace(config=SimpleNamespace(components=components))


def test_rows_end_today_and_skip_undriven_days() -> None:
    rows = daily_rows([15.1, 0.0, 16.2, 17.0, 0.0, 14.8, 18.3], date(2026, 3, 30), BERLIN)

    assert [(start.isoformat(), value) for start, value in rows] == [
        ("2026-03-24T00:00:00+01:00", 15.1),
        ("2026-03-26T00:00:00+01:00", 16.2),
        ("2026-03-27T00:00:00+01:00", 17.0),
        # 29 March: clocks go forward, the day still starts at local midnight
        ("2026-03-29T00:00:00+01:00", 14.8),
        ("2026-03-30T00:00:00+02:00", 18.3),
    ]


def test_short_series_cannot_be_dated() -> None:
    assert daily_rows([15.1, 16.2], date(2026, 3, 30), BERLIN) == []


def test_import_writes_both_graphs(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(monkeypatch)
    # 23:30 UTC on 6 Dec is already 7 Dec in Berlin.
    fetched = int(datetime(2026, 12, 6, 23, 30, tzinfo=UTC).timestamp())
    energy = _energy(
        ["15.1", "0", "16.2", "17.0", "0", "14.8", "18.3"],
        ["16", "16", "16", "16", "16", "16", "16"],
        fetched,
    )

    async_import_consumption_history(_hass(), VIN, "Seal", energy)

    assert len(calls) == 2
    meta, rows = calls[0]
    assert meta["statistic_id"] == "byd_vehicle:lgxce4cb0s0000001_daily_consumption"
    assert valid_statistic_id(meta["statistic_id"])
    assert meta["source"] == "byd_vehicle"
    assert meta["name"] == "Seal daily consumption"
    assert meta["unit_of_measurement"] == "kWh/100km"
    assert meta["unit_class"] == "energy_distance"
    assert meta["has_sum"] is False
    assert rows[-1]["start"] == datetime(2026, 12, 7, tzinfo=BERLIN)
    assert rows[-1]["mean"] == rows[-1]["min"] == rows[-1]["max"] == 18.3
    assert len(rows) == 5

    meta, rows = calls[1]
    assert meta["statistic_id"].endswith("_daily_consumption_model_average")
    assert valid_statistic_id(meta["statistic_id"])
    assert len(rows) == 7
    assert rows[0]["start"] == datetime(2026, 12, 1, tzinfo=BERLIN)


def test_series_with_dropped_day_is_not_imported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(monkeypatch)
    energy = _energy(["15", "--", "16", "17", "18", "19", "20"], [], 1765000000)

    async_import_consumption_history(_hass(), VIN, "Seal", energy)

    assert calls == []


def test_without_recorder_nothing_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(monkeypatch)
    energy = _energy(["15"] * 7, ["16"] * 7, 1765000000)

    async_import_consumption_history(_hass(with_recorder=False), VIN, "Seal", energy)

    assert calls == []
