"""Select entities for BYD Vehicle seat climate and airflow control."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from pybyd._capabilities.seat import SeatLevel, SeatPosition
from pybyd.models.hvac import HvacWindMode
from pybyd.models.realtime import SeatHeatVentState
from pybyd.models.vehicle import Vehicle

from .const import CONF_CLIMATE_DURATION, DEFAULT_CLIMATE_DURATION, DOMAIN
from .coordinator import BydDataUpdateCoordinator
from .entity import BydActionEntity, BydClimateSettingEntity

# Derive options from the enum – single source of truth, no duplicate mappings.
SEAT_LEVEL_OPTIONS = [s.name.lower() for s in SeatHeatVentState if s.value > 0]

# Map UI option text → SeatLevel used by the pyBYD capability.
_OPTION_TO_LEVEL: dict[str, SeatLevel] = {
    "off": SeatLevel.OFF,
    "low": SeatLevel.LOW,
    "high": SeatLevel.HIGH,
}


def _seat_status_to_option(value: Any) -> str | None:
    """Map a seat status value to a UI option label.

    Uses ``SeatHeatVentState`` member names directly so there is no
    separate int<->string mapping to keep in sync.

    Returns ``None`` when *value* is ``None``, ``NO_DATA`` (0), ``UNKNOWN``
    (-1) or unparseable. The car reports a real "off" as ``OFF`` (1), so a
    missing reading must not be shown as "off": Home Assistant then shows
    the entity as unknown instead of guessing.
    """
    if value is None:
        return None
    if not isinstance(value, SeatHeatVentState):
        try:
            value = SeatHeatVentState(int(value))
        except (TypeError, ValueError):
            return None
    return value.name.lower() if value.value > 0 else None


@dataclass(frozen=True, kw_only=True)
class BydSeatClimateDescription(SelectEntityDescription):
    """Describe a BYD seat climate select entity."""

    seat_position: SeatPosition
    """pyBYD seat position."""
    mode: str
    """``'heat'`` or ``'vent'``."""
    hvac_attr: str
    """Attribute name on HVAC / realtime status for current state."""
    capability_key: str
    """Normalized pyBYD capability flag name."""


SEAT_CLIMATE_DESCRIPTIONS: tuple[BydSeatClimateDescription, ...] = (
    BydSeatClimateDescription(
        key="driver_seat_heat",
        icon="mdi:car-seat-heater",
        seat_position=SeatPosition.DRIVER,
        mode="heat",
        hvac_attr="main_seat_heat_state",
        capability_key="driver_seat_heat",
    ),
    BydSeatClimateDescription(
        key="driver_seat_ventilation",
        icon="mdi:car-seat-cooler",
        seat_position=SeatPosition.DRIVER,
        mode="vent",
        hvac_attr="main_seat_ventilation_state",
        capability_key="driver_seat_ventilation",
    ),
    BydSeatClimateDescription(
        key="passenger_seat_heat",
        icon="mdi:car-seat-heater",
        seat_position=SeatPosition.COPILOT,
        mode="heat",
        hvac_attr="copilot_seat_heat_state",
        capability_key="passenger_seat_heat",
    ),
    BydSeatClimateDescription(
        key="passenger_seat_ventilation",
        icon="mdi:car-seat-cooler",
        seat_position=SeatPosition.COPILOT,
        mode="vent",
        hvac_attr="copilot_seat_ventilation_state",
        capability_key="passenger_seat_ventilation",
    ),
    BydSeatClimateDescription(
        key="rear_left_seat_heat",
        icon="mdi:car-seat-heater",
        seat_position=SeatPosition.REAR_LEFT,
        mode="heat",
        hvac_attr="lr_seat_heat_state",
        capability_key="rear_left_seat_heat",
    ),
    BydSeatClimateDescription(
        key="rear_left_seat_ventilation",
        icon="mdi:car-seat-cooler",
        seat_position=SeatPosition.REAR_LEFT,
        mode="vent",
        hvac_attr="lr_seat_ventilation_state",
        capability_key="rear_left_seat_ventilation",
    ),
    BydSeatClimateDescription(
        key="rear_right_seat_heat",
        icon="mdi:car-seat-heater",
        seat_position=SeatPosition.REAR_RIGHT,
        mode="heat",
        hvac_attr="rr_seat_heat_state",
        capability_key="rear_right_seat_heat",
    ),
    BydSeatClimateDescription(
        key="rear_right_seat_ventilation",
        icon="mdi:car-seat-cooler",
        seat_position=SeatPosition.REAR_RIGHT,
        mode="vent",
        hvac_attr="rr_seat_ventilation_state",
        capability_key="rear_right_seat_ventilation",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up BYD select entities from a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinators: dict[str, BydDataUpdateCoordinator] = data["coordinators"]

    climate_duration = entry.options.get(
        CONF_CLIMATE_DURATION, DEFAULT_CLIMATE_DURATION
    )

    entities: list[SelectEntity] = []
    for vin, coordinator in coordinators.items():
        vehicle = coordinator.vehicle
        if coordinator.capability_available("climate"):
            entities.append(
                BydClimateAirflowSelect(coordinator, vin, vehicle, climate_duration)
            )
        for description in SEAT_CLIMATE_DESCRIPTIONS:
            if not coordinator.capability_available(description.capability_key):
                continue
            entities.append(
                BydSeatClimateSelect(coordinator, vin, vehicle, description)
            )

    async_add_entities(entities)


class BydSeatClimateSelect(BydActionEntity, SelectEntity):
    """Select entity for a single seat heating/ventilation level.

    Commands are dispatched through ``car.seat.heat()`` /
    ``car.seat.ventilation()`` which handle ``SeatClimateParams``
    assembly and projections internally.
    """

    _attr_has_entity_name = True
    _attr_options = SEAT_LEVEL_OPTIONS

    entity_description: BydSeatClimateDescription

    def __init__(
        self,
        coordinator: BydDataUpdateCoordinator,
        vin: str,
        vehicle: Vehicle,
        description: BydSeatClimateDescription,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_translation_key = description.key
        self._vin = vin
        self._vehicle = vehicle
        self._attr_unique_id = f"{vin}_select_{description.key}"

    @property
    def current_option(self) -> str | None:
        """Return the currently selected option."""
        attr = self.entity_description.hvac_attr
        for source in (self._get_hvac_status(), self._get_realtime()):
            if source is None:
                continue
            option = _seat_status_to_option(getattr(source, attr, None))
            if option is not None:
                return option
        # No source has a real reading: report unknown rather than guess "off".
        return None

    async def async_select_option(self, option: str) -> None:
        """Set the seat climate level via pyBYD capability."""
        self._ensure_action_allowed()
        desc = self.entity_description

        level = _OPTION_TO_LEVEL.get(option)
        if level is None:
            return

        car = self.coordinator.car
        if car is None:
            return

        if desc.mode == "heat":
            await self._execute_car_command(
                car.seat.heat(desc.seat_position, level),
                command=f"seat_climate_{desc.key}",
            )
        else:
            await self._execute_car_command(
                car.seat.ventilation(desc.seat_position, level),
                command=f"seat_climate_{desc.key}",
            )


class BydClimateAirflowSelect(BydClimateSettingEntity, SelectEntity):
    """Vents used by the climate.

    Live while climate is running, otherwise a choice for the next start.
    Switches the car to manual A/C.  Only confirmed on a Dolphin Surf, so
    disabled by default.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "climate_airflow"
    _attr_icon = "mdi:air-conditioner"
    _attr_entity_registry_enabled_default = False
    _attr_options = [mode.name.lower() for mode in HvacWindMode if mode.value > 0]

    def __init__(
        self,
        coordinator: BydDataUpdateCoordinator,
        vin: str,
        vehicle: Vehicle,
        climate_duration: int = DEFAULT_CLIMATE_DURATION,
    ) -> None:
        super().__init__(coordinator)
        self._vin = vin
        self._vehicle = vehicle
        self._climate_duration = climate_duration
        self._attr_unique_id = f"{vin}_select_climate_airflow"

    @property
    def current_option(self) -> str | None:
        """Return the running vents, else the ones picked for the next start."""
        mode: int | None = self.coordinator.climate_wind_mode
        if self._get_ac_running() is True:
            hvac = self._get_hvac_status()
            mode = hvac.wind_mode if hvac is not None else None
        if mode is None or mode < 1:
            return None
        return HvacWindMode(mode).name.lower()

    async def async_select_option(self, option: str) -> None:
        """Set the vents, applied now if running, else on the next start."""
        mode = int(HvacWindMode[option.upper()])
        if self._get_ac_running() is True:
            await self._change_running_climate(wind_mode=mode)
        else:
            self.coordinator.climate_wind_mode = mode
        self.async_write_ha_state()
