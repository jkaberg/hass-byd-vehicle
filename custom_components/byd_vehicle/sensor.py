"""Sensors for BYD Vehicle."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfEnergyDistance,
    UnitOfLength,
    UnitOfPower,
    UnitOfPressure,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pybyd.models.realtime import TirePressureUnit
from pybyd.models.vehicle import EnergyType, Vehicle

from .const import DOMAIN
from .coordinator import BydDataUpdateCoordinator
from .entity import BydVehicleEntity
from .plans import plan_summary

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Simple presentation-level validators (pyBYD state engine handles deeper
# quality guards; these cover HA display edge-cases only).
# ---------------------------------------------------------------------------

FieldValidator = Callable[[Any, Any], Any]


def keep_previous_when_zero(previous: Any, current: Any) -> Any:
    """Return *previous* when *current* is zero or None.

    Prevents transient ``0 %`` SOC values from showing in the HA UI
    when the vehicle sends stale/invalid telemetry.
    """
    if current is None or current == 0:
        return previous
    return current


def _normalize_epoch(value: Any) -> datetime | None:
    """Ensure a pre-parsed BydTimestamp is UTC-aware, or return None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value
    return None


def _snap_whole_hour_offset(
    value: datetime,
    reference: datetime | None,
) -> datetime | None:
    """Remove a clean whole-hour offset of *value* relative to *reference*.

    Returns the corrected value when the gap between *value* and
    *reference* is within 5 minutes of a non-zero whole number of hours;
    otherwise returns ``None`` to signal "no correction applied" (either
    because there is no reference, the gap is already sub-hour, or it is
    not close enough to a whole hour to be a timezone-style shift).
    """
    if reference is None:
        return None

    delta = value - reference
    whole_hours = round(delta.total_seconds() / 3600)
    if whole_hours == 0:
        return None

    whole_hour_delta = timedelta(hours=whole_hours)
    if abs(delta - whole_hour_delta) > timedelta(minutes=5):
        return None

    return value - whole_hour_delta


def _normalize_gps_timestamp(
    gps_timestamp: datetime | None,
    realtime_timestamp: datetime | None,
    now: datetime | None = None,
) -> datetime | None:
    """Correct clean whole-hour GPS offsets.

    Some vehicles report GPS timestamps with a timezone-style encoding
    bug that shifts the value by an exact number of whole hours.  Two
    references are tried, in order:

    1. The realtime payload timestamp — catches a shift that affects
       only the GPS section (the case the original fix handled).
    2. The wall clock (*now*) — catches a *feed-wide* shift where the
       realtime timestamp carries the **same** offset, so the
       GPS-vs-realtime delta is ~0 and step 1 finds nothing.  This step
       only fires when the GPS timestamp lies in the *future*: a
       satellite fix can never be dated after the moment we received it,
       so a whole-hour future offset is unambiguously the encoding bug,
       whereas a past timestamp may simply be a stale/preserved fix and
       is left untouched to avoid over-correcting.
    """
    if gps_timestamp is None:
        return gps_timestamp

    corrected = _snap_whole_hour_offset(gps_timestamp, realtime_timestamp)
    if corrected is not None:
        return corrected

    if now is None:
        now = datetime.now(tz=UTC)
    if gps_timestamp > now:
        corrected = _snap_whole_hour_offset(gps_timestamp, now)
        if corrected is not None:
            return corrected

    return gps_timestamp


@dataclass(frozen=True, kw_only=True)
class BydSensorDescription(SensorEntityDescription):
    """Describe a BYD sensor."""

    source: str = "realtime"
    attr_key: str | None = None
    capability_key: str | None = None
    hybrid_only: bool = False
    value_fn: Callable[[Any], Any] | None = None
    unit_fn: Callable[[Any], str | None] | None = None
    state_attrs_fn: Callable[[Any], dict[str, Any]] | None = None
    validator_fn: FieldValidator | None = None
    available_fn: Callable[[Any], bool] | None = None
    """Optional predicate against the source object to mark the entity
    unavailable.  Returning ``False`` produces an HA "unavailable" state
    even when the source object exists (e.g. for the schedule-end-time
    sensor when the schedule is set to charge until full)."""


def _round_int_attr(attr: str) -> Callable[[Any], int | None]:
    """Create a converter that rounds a numeric attribute to an integer."""

    def _convert(obj: Any) -> int | None:
        value = getattr(obj, attr, None)
        if value is None:
            return None
        return int(round(float(value)))

    return _convert


_LEADING_NUMBER_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)")


def _parse_numeric_string(attr: str) -> Callable[[Any], float | None]:
    """Create a converter that parses a string attribute to float.

    Returns *None* for sentinel strings like ``"--"`` or non-numeric values.
    The BYD API sends several energy-related fields as strings. Some are
    bare numbers (e.g. ``"29.6"``) while others include unit suffixes
    (e.g. ``"18.4kW·h/100km"``, ``"11.9度/百公里"``). The fallback regex
    extracts the leading numeric portion so both styles parse cleanly.
    """

    def _convert(obj: Any) -> float | None:
        value = getattr(obj, attr, None)
        if value is None or value == "--":
            return None
        try:
            return float(value)
        except (ValueError, TypeError):
            if isinstance(value, str):
                match = _LEADING_NUMBER_RE.match(value)
                if match:
                    try:
                        return float(match.group(1))
                    except ValueError:
                        pass
            return None

    return _convert


def _positive_float_attr(attr: str) -> Callable[[Any], float | None]:
    """Create a converter returning *None* for negative sentinel values.

    The BYD API uses ``-1`` as a "not available" marker for several
    numeric fields (e.g. ``oilEndurance``).
    """

    def _convert(obj: Any) -> float | None:
        value = getattr(obj, attr, None)
        if value is None or value < 0:
            return None
        return float(value)

    return _convert


def _attr_getter(name: str) -> Callable[[Any], Any]:
    """Return a callable that reads attribute *name* from a source object."""

    def _get(obj: Any) -> Any:
        if obj is None:
            return None
        return getattr(obj, name, None)

    return _get


_WEEKDAY_LABELS: tuple[str, ...] = (
    "Mon",
    "Tue",
    "Wed",
    "Thu",
    "Fri",
    "Sat",
    "Sun",
)


def _format_charge_way(value: str | None) -> str | None:
    """Render the BYD ``chargeWay`` token as a human-readable repeat label.

    * ``"s"`` → ``"Single"``
    * ``"e"`` → ``"Every day"``
    * ``"0,1,2,3,4"`` → ``"Weekdays"``
    * ``"5,6"`` → ``"Weekends"``
    * other comma-separated weekday indices → ``"Custom (Mon, Wed, Fri)"``

    Falls back to the raw string for unparseable values so the sensor
    surfaces the truth rather than swallowing unknown formats silently.
    """
    if value is None or not value:
        return None
    if value == "s":
        return "Single"
    if value == "e":
        return "Every day"
    if value == "0,1,2,3,4":
        return "Weekdays"
    if value == "5,6":
        return "Weekends"
    try:
        indices = sorted({int(p.strip()) for p in value.split(",") if p.strip()})
    except ValueError:
        return value
    names = [_WEEKDAY_LABELS[i] for i in indices if 0 <= i < len(_WEEKDAY_LABELS)]
    if not names:
        return value
    return f"Custom ({', '.join(names)})"


def _eq_consumption_value(snap: Any) -> Any:
    """Return the 'Last 50km equivalent consumption' value.

    Prefers ``realtime.eq_consumption`` (the raw MQTT
    ``nearestEnergyConsumption`` summary, populated every poll cycle).
    Falls back to the HTTP equivalent based on the vehicle's
    energyType — ``avg_ev_consumption`` at et=0, otherwise
    ``avg_eq_oil_consumption``.
    """
    if snap is None:
        return None
    rt = getattr(snap, "realtime", None)
    if rt is not None:
        v = getattr(rt, "eq_consumption", None)
        if v is not None:
            return v
    energy = getattr(snap, "energy", None)
    if energy is None:
        return None
    nearest = getattr(energy, "nearest_energy_consumption", None)
    if nearest is None:
        return None
    energy_type = getattr(getattr(snap, "vehicle", None), "energy_type", EnergyType.EV)
    if energy_type in (EnergyType.ICE, EnergyType.HYBRID):
        return getattr(nearest, "avg_eq_oil_consumption", None)
    return getattr(nearest, "avg_ev_consumption", None)


def _eq_consumption_unit(snap: Any) -> Any:
    """Return the matching unit for ``_eq_consumption_value``."""
    if snap is None:
        return None
    rt = getattr(snap, "realtime", None)
    if rt is not None:
        u = getattr(rt, "eq_consumption_unit", None)
        if u:
            return u
    energy = getattr(snap, "energy", None)
    if energy is None:
        return None
    nearest = getattr(energy, "nearest_energy_consumption", None)
    if nearest is None:
        return None
    energy_type = getattr(getattr(snap, "vehicle", None), "energy_type", EnergyType.EV)
    if energy_type in (EnergyType.ICE, EnergyType.HYBRID):
        return getattr(nearest, "oil_unit", None) or None
    return getattr(nearest, "ev_unit", None) or None


_KM_PER_MILE = 1.609344


def _to_per_100km(value: Any, unit: Any) -> tuple[Any, Any]:
    """Convert a per-100-miles consumption figure to per-100-km.

    Units that are not per-100-miles pass through unchanged.
    """
    if not isinstance(unit, str) or value is None:
        return value, unit
    base, sep, distance = unit.rpartition("/")
    if not sep or distance.lower() not in ("100mi", "100mile", "100miles"):
        return value, unit
    try:
        converted = round(float(value) / _KM_PER_MILE, 1)
    except (TypeError, ValueError):
        return value, unit
    return converted, f"{base}/100km"


def _merged_consumption(
    rt_attr: str,
    rt_unit_attr: str,
    energy_section: str,
    energy_attr: str,
    energy_unit_attr: str,
) -> tuple[Callable[[Any], Any], Callable[[Any], str | None]]:
    """Return (value_fn, unit_fn) for a realtime/energy merged consumption.

    The value and unit are picked from the same source, then normalised to
    per-100-km. The BYD cloud reports the realtime figure per 100 km while
    the energy endpoint follows the car's display units, so without the
    normalisation the unit flips with whichever source wins the poll, which
    breaks long-term statistics (issue #181).
    """

    def _pair(snap: Any) -> tuple[Any, Any]:
        if snap is None:
            return None, None
        rt = getattr(snap, "realtime", None)
        if rt is not None:
            value = getattr(rt, rt_attr, None)
            if value is not None:
                return _to_per_100km(value, getattr(rt, rt_unit_attr, None))
        section = getattr(getattr(snap, "energy", None), energy_section, None)
        if section is None:
            return None, None
        return _to_per_100km(
            getattr(section, energy_attr, None),
            getattr(section, energy_unit_attr, None),
        )

    def _value(snap: Any) -> Any:
        return _pair(snap)[0]

    def _unit(snap: Any) -> str | None:
        unit = _pair(snap)[1]
        return unit if isinstance(unit, str) and unit else None

    return _value, _unit


_LAST_50KM_EV_VALUE, _LAST_50KM_EV_UNIT = _merged_consumption(
    "energy_consumption_ev",
    "energy_consumption_ev_unit",
    "nearest_energy_consumption",
    "avg_ev_consumption",
    "ev_unit",
)
_LAST_50KM_FUEL_VALUE, _LAST_50KM_FUEL_UNIT = _merged_consumption(
    "energy_consumption_fuel",
    "energy_consumption_fuel_unit",
    "nearest_energy_consumption",
    "avg_oil_consumption",
    "oil_unit",
)
_LIFETIME_EV_VALUE, _LIFETIME_EV_UNIT = _merged_consumption(
    "total_consumption_en_ev",
    "total_consumption_en_ev_unit",
    "cumulative_energy_consumption",
    "avg_ev_consumption",
    "ev_unit",
)
_LIFETIME_FUEL_VALUE, _LIFETIME_FUEL_UNIT = _merged_consumption(
    "total_consumption_en_fuel",
    "total_consumption_en_fuel_unit",
    "cumulative_energy_consumption",
    "avg_oil_consumption",
    "oil_unit",
)


def _lifetime_leg(rt: Any, field: str, leg: str, unit: str) -> Any:
    """Return one leg of a lifetime rate in *unit*, or ``None``.

    Reads pyBYD's per-leg split of *field* and converts per-100-miles
    figures (``totalEnergy`` follows the car's display units). A leg in any
    other unit yields ``None`` rather than a mislabelled figure.
    """
    value, leg_unit = _to_per_100km(
        getattr(rt, f"{field}_{leg}", None), getattr(rt, f"{field}_{leg}_unit", None)
    )
    return value if leg_unit == unit else None


def _lifetime_ev_rate(field: str) -> Callable[[Any], Any]:
    """Create a value_fn for the EV leg of a lifetime rate, in kWh/100km.

    A payload without an EV leg (pure ICE, or a hybrid reporting fuel only)
    reads ``None``; its figure is in the fuel attributes.
    """
    unit = UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM
    return lambda rt: _lifetime_leg(rt, field, "ev", unit)


def _lifetime_fuel_rate_attrs(field: str) -> Callable[[Any], dict[str, Any]]:
    """Create a state_attrs_fn exposing the fuel leg of a lifetime rate.

    The attributes are absent when the payload has no fuel leg (BEVs).
    """

    def _get(rt: Any) -> dict[str, Any]:
        value = _lifetime_leg(rt, field, "fuel", "L/100km")
        if value is None:
            return {}
        return {"fuel_consumption": value, "fuel_consumption_unit": "L/100km"}

    return _get


SENSOR_DESCRIPTIONS: tuple[BydSensorDescription, ...] = (
    # =============================================
    # Realtime: primary sensors (enabled by default)
    # =============================================
    BydSensorDescription(
        key="elec_percent",
        source="realtime",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        validator_fn=keep_previous_when_zero,
    ),
    BydSensorDescription(
        key="endurance_mileage",
        source="realtime",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:map-marker-distance",
        value_fn=_round_int_attr("endurance_mileage"),
    ),
    BydSensorDescription(
        key="total_mileage",
        source="realtime",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:counter",
        value_fn=_round_int_attr("total_mileage"),
    ),
    BydSensorDescription(
        key="speed",
        source="realtime",
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.SPEED,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    BydSensorDescription(
        key="temp_in_car",
        source="realtime",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_round_int_attr("temp_in_car"),
        validator_fn=keep_previous_when_zero,
    ),
    # Tire pressures – unit resolved dynamically from tire_press_unit;
    # kPa is the default because most BYD vehicles report tirePressUnit=3.
    BydSensorDescription(
        key="left_front_tire_pressure",
        source="realtime",
        capability_key="direct_tpms",
        native_unit_of_measurement=UnitOfPressure.KPA,
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:car-tire-alert",
    ),
    BydSensorDescription(
        key="right_front_tire_pressure",
        source="realtime",
        capability_key="direct_tpms",
        native_unit_of_measurement=UnitOfPressure.KPA,
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:car-tire-alert",
    ),
    BydSensorDescription(
        key="left_rear_tire_pressure",
        source="realtime",
        capability_key="direct_tpms",
        native_unit_of_measurement=UnitOfPressure.KPA,
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:car-tire-alert",
    ),
    BydSensorDescription(
        key="right_rear_tire_pressure",
        source="realtime",
        capability_key="direct_tpms",
        native_unit_of_measurement=UnitOfPressure.KPA,
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:car-tire-alert",
    ),
    BydSensorDescription(
        key="battery_power",
        attr_key="gl",
        source="realtime",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # =============================================
    # HVAC: primary sensors (enabled by default)
    # =============================================
    BydSensorDescription(
        key="temp_out_car",
        source="hvac",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_round_int_attr("temp_out_car"),
        validator_fn=keep_previous_when_zero,
    ),
    BydSensorDescription(
        key="pm",
        source="hvac",
        native_unit_of_measurement="µg/m³",
        device_class=SensorDeviceClass.PM25,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # ===========================================================
    # Realtime: disabled by default (diagnostic / secondary data)
    # ===========================================================
    # Alt battery / range fields
    BydSensorDescription(
        key="power_battery",
        source="realtime",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        validator_fn=keep_previous_when_zero,
    ),
    BydSensorDescription(
        key="ev_endurance",
        source="realtime",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_round_int_attr("ev_endurance"),
    ),
    BydSensorDescription(
        key="endurance_mileage_v2",
        source="realtime",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_round_int_attr("endurance_mileage_v2"),
    ),
    BydSensorDescription(
        key="total_mileage_v2",
        source="realtime",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_round_int_attr("total_mileage_v2"),
    ),
    # Charging detail from realtime
    # Source the charging-state value from the smart-charging endpoint:
    # the realtime payload reports ``chargingState=-1`` permanently on
    # Sealion 7 (and other EU 2024 cars) while the charging endpoint
    # returns the real numeric state (15=connected, 1=charging, …).
    # See issue #115.
    BydSensorDescription(
        key="charging_state",
        source="charging",
        icon="mdi:ev-station",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="charge_state",
        source="realtime",
        icon="mdi:ev-station",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="wait_status",
        source="realtime",
        icon="mdi:timer-sand",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="full_hour",
        source="realtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:clock-outline",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="full_minute",
        source="realtime",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:clock-outline",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="remaining_hours",
        source="realtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:clock-outline",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="remaining_minutes",
        source="realtime",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:clock-outline",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Combined ``remaining_hours``/``remaining_minutes`` realtime fields,
    # rendered as a single ``HH:MM`` string.  Only populates while
    # actively charging — both source fields are ``-1`` (sentinel)
    # otherwise, so the sensor stays unavailable instead of showing
    # ``00:00``.  ``full_hour``/``full_minute`` always read ``-1`` even
    # mid-charge per the active-charging capture, so they're unused.
    BydSensorDescription(
        key="charge_remaining_time",
        source="realtime",
        available_fn=lambda obj: (
            obj is not None
            and getattr(obj, "remaining_hours", None) is not None
            and getattr(obj, "remaining_minutes", None) is not None
        ),
        value_fn=lambda obj: (
            f"{obj.remaining_hours:02d}:{obj.remaining_minutes:02d}"
            if obj is not None
            and obj.remaining_hours is not None
            and obj.remaining_minutes is not None
            else None
        ),
        icon="mdi:battery-clock",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Unmapped: ``totalPower`` is ``0.0`` in every payload captured so far,
    # on every vehicle and region (issue #175).
    BydSensorDescription(
        key="total_power",
        source="realtime",
        icon="mdi:flash",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="nearest_energy_consumption",
        source="realtime",
        icon="mdi:lightning-bolt",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_parse_numeric_string("nearest_energy_consumption"),
    ),
    BydSensorDescription(
        key="recent_50km_energy",
        source="realtime",
        icon="mdi:lightning-bolt",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_parse_numeric_string("recent_50km_energy"),
    ),
    # Fuel (hybrid vehicles)
    BydSensorDescription(
        key="oil_endurance",
        source="realtime",
        hybrid_only=True,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:gas-station",
        entity_registry_enabled_default=True,
        value_fn=_round_int_attr("oil_endurance"),
    ),
    BydSensorDescription(
        key="oil_percent",
        source="realtime",
        hybrid_only=True,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:gas-station",
        entity_registry_enabled_default=True,
    ),
    # Unmapped despite the name: ``totalOil`` is ``0.0`` in every payload
    # captured so far, hybrids included (issue #175).
    BydSensorDescription(
        key="total_oil",
        source="realtime",
        hybrid_only=True,
        icon="mdi:gas-station",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # System indicators
    BydSensorDescription(
        key="engine_status",
        source="realtime",
        hybrid_only=True,
        icon="mdi:engine",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="epb",
        source="realtime",
        # The ``epb`` field returns ``-1`` while the car is asleep or
        # otherwise unable to report EPB state; without this guard the
        # diagnostic sensor surfaces a literal ``-1`` as its state.
        value_fn=lambda obj: (
            None
            if obj is None or not isinstance(getattr(obj, "raw", None), dict)
            else (None if obj.raw.get("epb", -1) < 0 else obj.raw.get("epb"))
        ),
        icon="mdi:car-brake-parking",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="ect_value",
        source="realtime",
        hybrid_only=True,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:coolant-temperature",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # =========================================
    # HVAC: standalone sensors (not climate)
    # =========================================
    BydSensorDescription(
        key="refrigerator_state",
        source="hvac",
        icon="mdi:fridge",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="refrigerator_door_state",
        source="hvac",
        icon="mdi:fridge",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # ==========================================
    # Realtime: additional diagnostic sensors
    #   (disabled by default)
    # ==========================================
    BydSensorDescription(
        key="total_energy",
        source="realtime",
        icon="mdi:flash",
        native_unit_of_measurement=UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_lifetime_ev_rate("total_energy"),
        state_attrs_fn=_lifetime_fuel_rate_attrs("total_energy"),
    ),
    BydSensorDescription(
        key="nearest_energy_consumption_unit",
        source="realtime",
        icon="mdi:lightning-bolt",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="endurance_mileage_v2_unit",
        source="realtime",
        icon="mdi:map-marker-distance",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="total_mileage_v2_unit",
        source="realtime",
        icon="mdi:counter",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Charge rate
    BydSensorDescription(
        key="rate",
        source="realtime",
        icon="mdi:ev-station",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Energy consumption rates
    BydSensorDescription(
        key="energy_consumption",
        source="realtime",
        icon="mdi:lightning-bolt",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_parse_numeric_string("energy_consumption"),
    ),
    BydSensorDescription(
        key="total_consumption",
        source="realtime",
        icon="mdi:lightning-bolt",
        native_unit_of_measurement=UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_lifetime_ev_rate("total_consumption"),
        state_attrs_fn=_lifetime_fuel_rate_attrs("total_consumption"),
    ),
    BydSensorDescription(
        key="total_consumption_en",
        source="realtime",
        icon="mdi:lightning-bolt",
        native_unit_of_measurement=UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_lifetime_ev_rate("total_consumption_en"),
        state_attrs_fn=_lifetime_fuel_rate_attrs("total_consumption_en"),
    ),
    # Warning indicators (as numeric sensors)
    BydSensorDescription(
        key="ok_light",
        source="realtime",
        icon="mdi:check-circle",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="power_battery_connection",
        source="realtime",
        # Mirrors the ``epb`` guard above: this field reports ``-1``
        # while telemetry is stale and surfaces as a literal ``-1``
        # state on the diagnostic sensor without filtering.
        value_fn=lambda obj: (
            None
            if obj is None or not isinstance(getattr(obj, "raw", None), dict)
            else (
                None
                if obj.raw.get("powerBatteryConnection", -1) < 0
                else obj.raw.get("powerBatteryConnection")
            )
        ),
        icon="mdi:battery-alert",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="ins",
        source="realtime",
        icon="mdi:shield-car",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Misc
    BydSensorDescription(
        key="repair_mode_switch",
        source="realtime",
        icon="mdi:wrench",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="vehicle_time_zone",
        source="realtime",
        icon="mdi:clock-outline",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # ==========================================
    # Last updated timestamp
    # ==========================================
    BydSensorDescription(
        key="last_updated",
        source="realtime",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="gps_last_updated",
        source="gps",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:crosshairs-gps",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # ==========================================
    # Merged hybrid leg averages (realtime + energy endpoints carry
    # the same value at different update cadences). Each merged sensor
    # prefers the realtime field — updated every poll — and falls back
    # to the energy-endpoint field — refreshed on Fetch energy data.
    # ==========================================
    BydSensorDescription(
        key="last_50km_avg_ev_consumption",
        source="snapshot",
        value_fn=_LAST_50KM_EV_VALUE,
        unit_fn=_LAST_50KM_EV_UNIT,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:lightning-bolt",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="last_50km_avg_fuel_consumption",
        source="snapshot",
        hybrid_only=True,
        value_fn=_LAST_50KM_FUEL_VALUE,
        unit_fn=_LAST_50KM_FUEL_UNIT,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:gas-station",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="lifetime_avg_ev_consumption",
        source="snapshot",
        value_fn=_LIFETIME_EV_VALUE,
        unit_fn=_LIFETIME_EV_UNIT,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:lightning-bolt",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="lifetime_avg_fuel_consumption",
        source="snapshot",
        hybrid_only=True,
        value_fn=_LIFETIME_FUEL_VALUE,
        unit_fn=_LIFETIME_FUEL_UNIT,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:gas-station",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # ==========================================
    # EnergyConsumption (getEnergyConsumption only)
    # ==========================================
    BydSensorDescription(
        key="energy_cumulative_total_mileage",
        source="energy_cumulative",
        capability_key="energy_analysis",
        attr_key="total_mileage",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:counter",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="energy_last_50km_ev_consumption",
        source="energy_nearest",
        capability_key="energy_analysis",
        attr_key="ev_consumption",
        unit_fn=_attr_getter("ev_value_unit"),
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:lightning-bolt",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="energy_last_50km_oil_consumption",
        source="energy_nearest",
        capability_key="energy_analysis",
        hybrid_only=True,
        attr_key="oil_consumption",
        unit_fn=_attr_getter("oil_value_unit"),
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:gas-station",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="last_50km_avg_eq_consumption",
        source="snapshot",
        value_fn=_eq_consumption_value,
        unit_fn=_eq_consumption_unit,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fuel",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="energy_last_50km_drive_distribution",
        source="energy_nearest",
        capability_key="energy_analysis",
        attr_key="drive_distribution",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:steering",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="energy_last_50km_elect_distribution",
        source="energy_nearest",
        capability_key="energy_analysis",
        attr_key="elect_distribution",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:lightning-bolt",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="energy_last_50km_air_distribution",
        source="energy_nearest",
        capability_key="energy_analysis",
        attr_key="air_distribution",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:air-conditioner",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="energy_last_50km_other_distribution",
        source="energy_nearest",
        capability_key="energy_analysis",
        attr_key="other_distribution",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:dots-horizontal",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # ==========================================
    # EnergyConsumption — 7-day graph series.
    # Exposes today's value (last element) as the sensor state and
    # the full series as ``daily_values`` extra state attribute.
    # ==========================================
    BydSensorDescription(
        key="energy_self_graph_today",
        source="energy_self_graph",
        capability_key="energy_analysis",
        value_fn=lambda obj: (
            obj.energy_consumption[-1]
            if obj is not None and obj.energy_consumption
            else None
        ),
        unit_fn=_attr_getter("energy_consumption_unit"),
        state_attrs_fn=lambda obj: (
            {
                "daily_values": list(obj.energy_consumption),
            }
            if obj is not None and obj.energy_consumption
            else {}
        ),
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:chart-line",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="energy_auto_model_graph_today",
        source="energy_auto_model_graph",
        capability_key="energy_analysis",
        value_fn=lambda obj: (
            obj.energy_consumption[-1]
            if obj is not None and obj.energy_consumption
            else None
        ),
        unit_fn=_attr_getter("energy_consumption_unit"),
        state_attrs_fn=lambda obj: (
            {
                "daily_values": list(obj.energy_consumption),
            }
            if obj is not None and obj.energy_consumption
            else {}
        ),
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:chart-line",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # --- Smart-charging schedule (sourced from /control/smartCharge/homePage) ---
    BydSensorDescription(
        key="scheduled_charge_start_time",
        source="charging_schedule_charge",
        capability_key="start_charge",
        value_fn=lambda obj: (
            obj.start_time.strftime("%H:%M")
            if obj is not None and obj.start_time is not None
            else None
        ),
        icon="mdi:calendar-clock",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="scheduled_charge_end_time",
        source="charging_schedule_charge",
        capability_key="start_charge",
        # ``charge_until_full`` flags the wire sentinel ``"full"`` —
        # there's no clock-time end, so surface as unavailable rather
        # than showing a misleading value.
        available_fn=lambda obj: (
            obj is not None and obj.end_time is not None and not obj.charge_until_full
        ),
        value_fn=lambda obj: (
            obj.end_time.strftime("%H:%M")
            if obj is not None and obj.end_time is not None
            else None
        ),
        icon="mdi:calendar-clock",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BydSensorDescription(
        key="scheduled_charge_repeat",
        source="charging_schedule_charge",
        capability_key="start_charge",
        value_fn=lambda obj: (
            _format_charge_way(obj.charge_way) if obj is not None else None
        ),
        icon="mdi:calendar-refresh",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


class BydLatestNotificationSensor(BydVehicleEntity, SensorEntity):
    """Newest unread message in the account's BYD inbox.

    The inbox is account-wide, so every vehicle on the entry shows the same
    message; the text names the car it is about.
    """

    _attr_translation_key = "latest_notification"
    _attr_icon = "mdi:email-outline"

    def __init__(self, coordinator: BydDataUpdateCoordinator) -> None:
        self._vin = coordinator.vin
        self._vehicle = coordinator.vehicle
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.vin}_latest_notification"

    @property
    def native_value(self) -> str | None:
        """Return the newest message title."""
        messages = self.coordinator.inbox_messages
        return messages[0].title if messages else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the newest message text and time."""
        attributes = super().extra_state_attributes
        messages = self.coordinator.inbox_messages
        if messages:
            newest = messages[0]
            attributes["content"] = newest.content
            attributes["push_time"] = (
                newest.push_time.isoformat() if newest.push_time else None
            )
        attributes["unread_count"] = len(messages)
        return attributes


class BydNextClimatePlanSensor(BydVehicleEntity, SensorEntity):
    """Next run of any climate plan, with all plans as attributes.

    The attributes use the same fields as the climate plan services, so
    a plan's ``id`` can be looked up here.
    """

    _attr_translation_key = "next_climate_plan"
    _attr_icon = "mdi:calendar-clock"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: BydDataUpdateCoordinator) -> None:
        self._vin = coordinator.vin
        self._vehicle = coordinator.vehicle
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.vin}_next_climate_plan"

    def _summaries(self) -> list[dict[str, Any]]:
        plans = self.coordinator.standby_plans
        if plans is None:
            return []
        now = dt_util.now()
        offset = self.coordinator.temp_offset
        return [plan_summary(plan, temp_offset=offset, now=now) for plan in plans.plans]

    @property
    def native_value(self) -> datetime | None:
        """Return the soonest next run."""
        runs = [s["next_run"] for s in self._summaries() if s["next_run"]]
        return datetime.fromisoformat(min(runs)) if runs else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose every plan."""
        attributes = super().extra_state_attributes
        attributes["plans"] = self._summaries()
        return attributes


class BydLastServiceMileageSensor(BydVehicleEntity, SensorEntity):
    """Odometer reading at the most recent workshop visit."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_service_mileage"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_icon = "mdi:wrench-clock"

    def __init__(self, coordinator: BydDataUpdateCoordinator) -> None:
        self._vin = coordinator.vin
        self._vehicle = coordinator.vehicle
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._vin}_sensor_last_service_mileage"

    @property
    def available(self) -> bool:
        """Available once the service history was fetched."""
        return super().available and self.coordinator.maintenance is not None

    @property
    def native_value(self) -> int | None:
        """Return the mileage of the latest service in km."""
        history = self.coordinator.maintenance
        latest = history.latest if history is not None else None
        return latest.mileage if latest is not None else None


class BydLastServiceDateSensor(BydVehicleEntity, SensorEntity):
    """Date of the most recent workshop visit."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_service_date"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.DATE
    _attr_icon = "mdi:calendar-wrench"

    def __init__(self, coordinator: BydDataUpdateCoordinator) -> None:
        self._vin = coordinator.vin
        self._vehicle = coordinator.vehicle
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._vin}_sensor_last_service_date"

    @property
    def available(self) -> bool:
        """Available once the service history was fetched."""
        return super().available and self.coordinator.maintenance is not None

    @property
    def native_value(self) -> date | None:
        """Return the date of the latest service."""
        history = self.coordinator.maintenance
        latest = history.latest if history is not None else None
        if latest is None or latest.service_date is None:
            return None
        return dt_util.as_local(latest.service_date).date()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the workshop and visit count."""
        history = self.coordinator.maintenance
        latest = history.latest if history is not None else None
        return {
            "shop_name": latest.shop_name if latest is not None else None,
            "service_count": len(history.records) if history is not None else 0,
        }


# Longest gap between two realtime samples that is still integrated.  Slow
# AC charging polls at most every 20 minutes; anything longer means the car
# slept, HA was down or polling was paused, and the power in between is
# unknown.
_CHARGED_ENERGY_MAX_GAP = timedelta(hours=1)


@dataclass(frozen=True)
class _PowerSample:
    """Charging power (W, into the pack) at a realtime timestamp."""

    timestamp: datetime
    power_w: float


def _charging_power_w(snapshot: Any) -> float | None:
    """Return the power going into the pack, in W.

    ``0.0`` when the car is not charging, ``None`` when it is charging but
    no power figure is available.  The charging state is read from both
    realtime and the charging endpoint, because several EU trims report
    ``chargingState=-1`` in realtime (same rule as the AC poll interval).
    ``gl`` is positive while charging on the cars seen so far; its absolute
    value is used, as the poll-interval logic does, in case a trim flips it.
    """
    realtime = getattr(snapshot, "realtime", None)
    if realtime is None:
        return None
    charging = getattr(snapshot, "charging", None)
    is_charging = bool(realtime.is_charging) or (
        charging is not None and bool(charging.is_charging)
    )
    if not is_charging:
        return 0.0
    if realtime.gl is not None:
        return abs(float(realtime.gl))
    if charging is not None and charging.charge_power is not None:
        unit = (charging.charge_power_unit or "kW").strip().lower()
        factor = 1.0 if unit == "w" else 1000.0
        return abs(float(charging.charge_power)) * factor
    return None


def _energy_between_kwh(previous: _PowerSample, current: _PowerSample) -> float:
    """Trapezoidal energy between two samples, in kWh.

    Returns ``0.0`` for gaps that are empty, negative or longer than
    :data:`_CHARGED_ENERGY_MAX_GAP`.
    """
    gap = current.timestamp - previous.timestamp
    if gap <= timedelta(0) or gap > _CHARGED_ENERGY_MAX_GAP:
        return 0.0
    mean_power_w = (previous.power_w + current.power_w) / 2
    return mean_power_w * gap.total_seconds() / 3600 / 1000


class BydChargedEnergySensor(BydVehicleEntity, RestoreSensor):
    """Lifetime energy charged into the battery, integrated from ``gl``.

    The BYD API has no charged-energy counter, so this sensor integrates
    the battery power over the realtime samples taken while charging.  It
    measures energy into the pack (after charger losses), so it reads
    lower than a wallbox meter.  The total survives restarts; the interval
    across a restart is not counted.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "charged_energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:battery-charging"

    def __init__(self, coordinator: BydDataUpdateCoordinator) -> None:
        self._vin = coordinator.vin
        self._vehicle = coordinator.vehicle
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._vin}_sensor_charged_energy"
        self._total_kwh = 0.0
        self._last_sample: _PowerSample | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the running total, then take the first sample."""
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        restored = last.native_value if last is not None else None
        if isinstance(restored, (int, float, Decimal)):
            self._total_kwh = max(float(restored), 0.0)
        self._add_sample()

    def _handle_coordinator_update(self) -> None:
        self._add_sample()
        super()._handle_coordinator_update()

    def _add_sample(self) -> None:
        """Integrate the newest realtime sample into the total."""
        snapshot = self._snapshot()
        realtime = getattr(snapshot, "realtime", None)
        timestamp = _normalize_epoch(getattr(realtime, "timestamp", None))
        if timestamp is None:
            return
        if self._last_sample is not None and timestamp <= self._last_sample.timestamp:
            return  # same (or older) payload served again
        power_w = _charging_power_w(snapshot)
        if power_w is None:
            # Charging with no power figure: don't bridge across this gap.
            self._last_sample = None
            return
        current = _PowerSample(timestamp, power_w)
        if self._last_sample is not None:
            self._total_kwh += _energy_between_kwh(self._last_sample, current)
        self._last_sample = current

    @property
    def native_value(self) -> float:
        """Return the energy charged so far, in kWh."""
        return round(self._total_kwh, 3)


async def _plans_supported(coordinator: BydDataUpdateCoordinator) -> bool:
    guest_check = getattr(coordinator, "guest_has_permission", None)
    if callable(guest_check) and not guest_check("21"):
        return False
    try:
        return await coordinator.async_get_standby_plans() is not None
    except UpdateFailed as exc:
        # transient, keep the sensor and let the telemetry poll retry
        _LOGGER.debug("Plan fetch failed at setup: error=%s", exc)
        return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up BYD sensors from a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinators: dict[str, BydDataUpdateCoordinator] = data["coordinators"]
    gps_coordinators = data.get("gps_coordinators", {})

    entities: list[SensorEntity] = []
    for vin, coordinator in coordinators.items():
        if coordinator.inbox_enabled:
            entities.append(BydLatestNotificationSensor(coordinator))
        if await _plans_supported(coordinator):
            entities.append(BydNextClimatePlanSensor(coordinator))
        entities.append(BydChargedEnergySensor(coordinator))
        if await coordinator.async_maintenance_supported():
            entities.append(BydLastServiceMileageSensor(coordinator))
            entities.append(BydLastServiceDateSensor(coordinator))
        vehicle = coordinator.vehicle
        for description in SENSOR_DESCRIPTIONS:
            if (
                description.capability_key is not None
                and not coordinator.capability_supported(
                    description.capability_key, guest_gated=False
                )
            ):
                continue
            if (
                description.hybrid_only
                and getattr(vehicle, "energy_type", None) == EnergyType.EV
            ):
                continue
            if description.key == "gps_last_updated":
                gps_coordinator = gps_coordinators.get(vin)
                if gps_coordinator is not None and coordinator.capability_available(
                    "location"
                ):
                    entities.append(
                        BydSensor(gps_coordinator, vin, vehicle, description)
                    )
                continue
            entities.append(BydSensor(coordinator, vin, vehicle, description))

    async_add_entities(entities)


_TIRE_PRESSURE_KEYS = {
    "left_front_tire_pressure",
    "right_front_tire_pressure",
    "left_rear_tire_pressure",
    "right_rear_tire_pressure",
}

_TIRE_UNIT_MAP = {
    TirePressureUnit.BAR: UnitOfPressure.BAR,
    TirePressureUnit.PSI: UnitOfPressure.PSI,
    TirePressureUnit.KPA: UnitOfPressure.KPA,
}


class BydSensor(BydVehicleEntity, SensorEntity):
    """Representation of a BYD vehicle sensor.

    All state is read from ``VehicleSnapshot`` sections via the
    base-class ``_get_source_obj()`` helper. No local shadow state.
    """

    _attr_has_entity_name = True
    entity_description: BydSensorDescription

    def __init__(
        self,
        coordinator: BydDataUpdateCoordinator,
        vin: str,
        vehicle: Vehicle,
        description: BydSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_translation_key = description.key
        self._vin = vin
        self._vehicle = vehicle
        self._attr_unique_id = f"{vin}_{description.source}_{description.key}"
        self._last_native_value: Any | None = None

        # Auto-disable sensors that return no data on first fetch.
        if description.entity_registry_enabled_default is not False:
            if self._resolve_validated_value() is None:
                self._attr_entity_registry_enabled_default = False

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_value(self) -> Any:
        """Extract the current value using the description's extraction logic."""
        key = self.entity_description.key

        # Timestamp sensors use the snapshot section's timestamp attribute.
        if key == "last_updated":
            realtime = self._get_realtime()
            if realtime is None:
                return None
            return _normalize_epoch(getattr(realtime, "timestamp", None))

        if key == "gps_last_updated":
            gps = self._get_gps()
            if gps is None:
                return None
            gps_timestamp = _normalize_epoch(getattr(gps, "gps_timestamp", None))
            realtime = self._get_realtime()
            realtime_timestamp = _normalize_epoch(getattr(realtime, "timestamp", None))
            return _normalize_gps_timestamp(gps_timestamp, realtime_timestamp)

        obj = self._get_source_obj(self.entity_description.source)
        if obj is None:
            return None

        if self.entity_description.value_fn is not None:
            return self.entity_description.value_fn(obj)

        attr = self.entity_description.attr_key or key
        value = getattr(obj, attr, None)
        enum_value = getattr(value, "value", None)
        if isinstance(enum_value, int):
            return enum_value
        return value

    def _resolve_validated_value(self) -> Any:
        """Resolve sensor value and apply optional per-entity validation."""
        value = self._resolve_value()
        validator = self.entity_description.validator_fn
        if validator is not None:
            value = validator(self._last_native_value, value)
        if value is not None:
            self._last_native_value = value
        return value

    # ------------------------------------------------------------------
    # Entity properties
    # ------------------------------------------------------------------

    @property
    def available(self) -> bool:
        """Return True when the coordinator has data for this source."""
        if self.entity_description.key in ("last_updated", "gps_last_updated"):
            return super().available and self._resolve_value() is not None
        if not super().available:
            return False
        obj = self._get_source_obj(self.entity_description.source)
        if obj is None:
            return False
        if self.entity_description.available_fn is not None:
            return bool(self.entity_description.available_fn(obj))
        return True

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit; tyres + per-leg energy fields resolve dynamically."""
        desc_unit = self.entity_description.native_unit_of_measurement
        if self.entity_description.unit_fn is not None:
            obj = self._get_source_obj(self.entity_description.source)
            if obj is not None:
                dynamic_unit = self.entity_description.unit_fn(obj)
                if dynamic_unit:
                    return dynamic_unit
            return desc_unit
        if self.entity_description.key not in _TIRE_PRESSURE_KEYS:
            return desc_unit
        obj = self._get_source_obj(self.entity_description.source)
        if obj is not None:
            api_unit = getattr(obj, "tire_press_unit", None)
            if api_unit is not None:
                return _TIRE_UNIT_MAP.get(api_unit, desc_unit)
        return desc_unit

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        return self._resolve_validated_value()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Merge VIN with description-supplied dynamic attributes."""
        attrs = super().extra_state_attributes
        if self.entity_description.state_attrs_fn is not None:
            obj = self._get_source_obj(self.entity_description.source)
            if obj is not None:
                extra = self.entity_description.state_attrs_fn(obj)
                if extra:
                    attrs = {**attrs, **extra}
        return attrs
