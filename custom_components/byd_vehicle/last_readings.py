"""Last realtime and GPS readings, kept across restarts and reloads."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from pybyd import VehicleSnapshot
from pybyd.models.gps import GpsInfo
from pybyd.models.realtime import VehicleRealtimeData
from pydantic import ValidationError

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION = 1
_SAVE_DELAY_SECONDS = 60


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, dict[str, Any]]]:
    return Store(
        hass, _STORE_VERSION, f"{DOMAIN}_last_readings_{entry_id}", private=True
    )


class LastReadings:
    """Remembers the last realtime and GPS reading of each car in an entry.

    BYD has no realtime data for a sleeping car, so after a restart there is
    nothing to show until it wakes. These readings fill that gap for display
    only: they never enter the pyBYD state, so commands and polling don't act
    on old data.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = _store(hass, entry_id)
        self._realtime: dict[str, VehicleRealtimeData] = {}
        self._gps: dict[str, GpsInfo] = {}
        self._save_pending = False

    async def async_load(self) -> None:
        """Load the saved readings, skipping any that no longer parse."""
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return
        for vin, sections in stored.items():
            if not isinstance(sections, dict):
                continue
            try:
                if realtime := sections.get("realtime"):
                    self._realtime[vin] = VehicleRealtimeData.model_validate(realtime)
                if gps := sections.get("gps"):
                    self._gps[vin] = GpsInfo.model_validate(gps)
            except ValidationError as exc:
                _LOGGER.debug(
                    "Saved readings ignored: vin=%s, errors=%d",
                    vin[-6:],
                    exc.error_count(),
                )

    @callback
    def async_update(self, vin: str, snapshot: VehicleSnapshot) -> None:
        """Remember the readings in *snapshot* and schedule a save."""
        changed = False
        if (
            snapshot.realtime is not None
            and snapshot.realtime is not self._realtime.get(vin)
        ):
            self._realtime[vin] = snapshot.realtime
            changed = True
        # a push can carry GPS without a position, keep the last known one
        gps = snapshot.gps
        if (
            gps is not None
            and gps.latitude is not None
            and gps.longitude is not None
            and gps is not self._gps.get(vin)
        ):
            self._gps[vin] = gps
            changed = True
        # every async_delay_save call moves the write further out, and a
        # driving car pushes more often than the delay
        if changed and not self._save_pending:
            self._save_pending = True
            self._store.async_delay_save(self._data_to_save, _SAVE_DELAY_SECONDS)

    def fill(
        self, vin: str, snapshot: VehicleSnapshot | None
    ) -> VehicleSnapshot | None:
        """Return *snapshot* with missing realtime/GPS taken from the last readings."""
        if snapshot is None:
            return None
        missing: dict[str, Any] = {}
        if snapshot.realtime is None and vin in self._realtime:
            missing["realtime"] = self._realtime[vin]
        if snapshot.gps is None and vin in self._gps:
            missing["gps"] = self._gps[vin]
        return replace(snapshot, **missing) if missing else snapshot

    async def async_flush(self) -> None:
        """Write a pending save now, so a reload reads the latest readings."""
        if self._save_pending:
            await self._store.async_save(self._data_to_save())

    @callback
    def _data_to_save(self) -> dict[str, dict[str, Any]]:
        self._save_pending = False
        data: dict[str, dict[str, Any]] = {}
        # raw is saved too, some sensors read it directly
        for vin, realtime in self._realtime.items():
            data.setdefault(vin, {})["realtime"] = realtime.model_dump(mode="json")
        for vin, gps in self._gps.items():
            data.setdefault(vin, {})["gps"] = gps.model_dump(mode="json")
        return data


async def async_remove_last_readings(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the saved readings of a removed config entry."""
    await _store(hass, entry_id).async_remove()
