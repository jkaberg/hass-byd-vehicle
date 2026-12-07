"""Keep the 7-day consumption graphs as long-term statistics.

``getEnergyConsumption`` only ever returns the last seven days
(``selfGraph`` for this car, ``autoModelGraph`` for the model average),
so the ``*_graph_today`` sensors lose every day once it rolls out of
the window.  Each successful energy fetch writes the series into the
recorder as external statistics, one row per day at local midnight, so
the history builds up and shows in a Statistics graph card.

The rows are upserted by start time: fetching again on the same day
overwrites the days already stored with the cloud's latest figures.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Length of the rolling window ``getEnergyConsumption`` returns.
GRAPH_DAYS = 7

# (graph attribute on EnergyConsumption, statistic id suffix, name suffix)
_SERIES: tuple[tuple[str, str, str], ...] = (
    ("self_graph", "daily_consumption", "daily consumption"),
    (
        "auto_model_graph",
        "daily_consumption_model_average",
        "daily consumption (model average)",
    ),
)

# Only kWh/100km has a recorder unit class; fuel rates have none.
_UNIT_CLASSES = {"kWh/100km": "energy_distance"}


def statistic_id(vin: str, suffix: str) -> str:
    """Return the external statistic id for one series of a vehicle."""
    return f"{DOMAIN}:{vin.lower()}_{suffix}"


def daily_rows(
    values: list[float], today: date, tz: Any
) -> list[tuple[datetime, float]]:
    """Map a 7-day series (oldest first, today last) to (day start, value).

    pyBYD drops ``--`` entries from the series, so a shorter list can no
    longer be matched to its days and yields nothing.  Days at 0 are left
    out: the car reports 0 for a day it was not driven, and a 0 would drag
    every weekly or monthly average down.
    """
    if len(values) != GRAPH_DAYS:
        return []
    rows: list[tuple[datetime, float]] = []
    for offset, value in enumerate(values):
        if not value:
            continue
        day = today - timedelta(days=GRAPH_DAYS - 1 - offset)
        start = datetime(day.year, day.month, day.day, tzinfo=tz)
        rows.append((start, float(value)))
    return rows


def async_import_consumption_history(
    hass: HomeAssistant, vin: str, vehicle_name: str, energy: Any
) -> None:
    """Write the 7-day graphs of one energy fetch into long-term statistics."""
    if energy is None or "recorder" not in hass.config.components:
        return

    # Imported here so the integration still loads without the recorder.
    from homeassistant.components.recorder.models import (
        StatisticData,
        StatisticMeanType,
        StatisticMetaData,
    )
    from homeassistant.components.recorder.statistics import (
        async_add_external_statistics,
    )

    tz = dt_util.get_default_time_zone()
    fetched = getattr(energy, "timestamp", None)
    today = (fetched if fetched is not None else dt_util.now()).astimezone(tz).date()

    for attr, id_suffix, name_suffix in _SERIES:
        graph = getattr(energy, attr, None)
        values = list(getattr(graph, "energy_consumption", None) or [])
        rows = daily_rows(values, today, tz)
        if not rows:
            if values:
                _LOGGER.debug(
                    "Not importing %s for vin=%s: expected %d days, got %s",
                    attr,
                    vin[-6:],
                    GRAPH_DAYS,
                    values,
                )
            continue
        unit = getattr(graph, "energy_consumption_unit", None) or None
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=f"{vehicle_name} {name_suffix}",
            source=DOMAIN,
            statistic_id=statistic_id(vin, id_suffix),
            unit_class=_UNIT_CLASSES.get(unit or ""),
            unit_of_measurement=unit,
        )
        statistics = [
            StatisticData(start=start, mean=value, min=value, max=value)
            for start, value in rows
        ]
        async_add_external_statistics(hass, metadata, statistics)
