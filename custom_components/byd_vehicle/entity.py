"""Base entity mixins for BYD Vehicle."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from pybyd import (
    BydApiError,
    BydControlPasswordError,
    BydEndpointNotSupportedError,
    BydRemoteControlError,
    BydTransportError,
    VehicleSnapshot,
)
from pybyd.models.energy import EnergyConsumption
from pybyd.models.gps import GpsInfo
from pybyd.models.hvac import HvacOverallStatus, HvacStatus
from pybyd.models.realtime import VehicleRealtimeData
from pybyd.models.vehicle import Vehicle

from .const import DOMAIN
from .coordinator import BydDataUpdateCoordinator, get_vehicle_display

_LOGGER = logging.getLogger(__name__)


class BydVehicleEntity(CoordinatorEntity[BydDataUpdateCoordinator]):
    """Mixin providing common properties for BYD vehicle entities.

    Subclasses must set ``_vin`` and ``_vehicle`` before calling
    ``super().__init__``.  Data is read from ``coordinator.data`` which
    is a :class:`VehicleSnapshot` — no local shadow state, no optimistic
    tracking.
    """

    _vin: str
    _vehicle: Vehicle

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info common to every BYD entity."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._vin)},
            name=get_vehicle_display(self._vehicle),
            manufacturer=self._vehicle.brand_name or "BYD",
            model=self._vehicle.model_name,
            serial_number=self._vin,
            hw_version=self._vehicle.tbox_version or None,
        )

    @property
    def available(self) -> bool:
        """Available when coordinator has a snapshot with vehicle data."""
        if not super().available:
            return False
        return self.coordinator.data is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return VIN as the default extra attribute."""
        return {"vin": self._vin}

    # ------------------------------------------------------------------
    # Snapshot data helpers
    # ------------------------------------------------------------------

    def _snapshot(self) -> VehicleSnapshot | None:
        """Return the coordinator's current snapshot."""
        return self.coordinator.data

    def _get_realtime(self) -> VehicleRealtimeData | None:
        """Return realtime data from the snapshot."""
        snap = self._snapshot()
        return snap.realtime if snap is not None else None

    def _get_hvac_status(self) -> HvacStatus | None:
        """Return HVAC status from the snapshot."""
        snap = self._snapshot()
        return snap.hvac if snap is not None else None

    def _get_ac_running(self) -> bool | None:
        """Return whether the climate is running, ``None`` when not reported.

        Reads ``hvac.status`` (ON/OFF) and falls back to realtime
        ``airRunState`` (``is_ac_running``), which follows the A/C in step
        with ``hvac.status`` (pyBYD #20). A missing or unrecognised value
        (e.g. ``status`` 0 or -1 after a failed or empty read) is not
        treated as off, so a remote user is not told the climate stopped
        when the car simply sent no reading.
        """
        hvac = self._get_hvac_status()
        status = getattr(hvac, "status", None) if hvac is not None else None
        if status is not None:
            try:
                state = HvacOverallStatus(int(status))
            except (TypeError, ValueError):
                state = None
            if state == HvacOverallStatus.ON:
                return True
            if state == HvacOverallStatus.OFF:
                return False
        realtime = self._get_realtime()
        if realtime is not None:
            running = getattr(realtime, "is_ac_running", None)
            if running is not None:
                return bool(running)
        return None

    def _get_gps(self) -> GpsInfo | None:
        """Return GPS data from the snapshot."""
        snap = self._snapshot()
        return snap.gps if snap is not None else None

    def _get_energy(self) -> EnergyConsumption | None:
        """Return energy-consumption data from the snapshot."""
        snap = self._snapshot()
        return snap.energy if snap is not None else None

    def _get_source_obj(self, source: str = "realtime") -> Any | None:
        """Return the snapshot section for the given *source* string.

        Supported values: ``"realtime"``, ``"hvac"``, ``"gps"``,
        ``"energy"``, ``"energy_cumulative"``, ``"energy_nearest"``,
        ``"energy_self_graph"``, ``"energy_auto_model_graph"``,
        ``"charging"``, ``"charging_schedule"``, ``"charging_schedule_charge"``,
        ``"charging_schedule_journey"``, ``"snapshot"`` (the full
        :class:`VehicleSnapshot` for cross-section merged value_fn lookups).
        """
        if source == "realtime":
            return self._get_realtime()
        if source == "hvac":
            return self._get_hvac_status()
        if source == "gps":
            return self._get_gps()
        if source == "energy":
            return self._get_energy()
        if source == "charging":
            snap = self._snapshot()
            return snap.charging if snap is not None else None
        if source == "snapshot":
            return self._snapshot()
        if source.startswith("energy_"):
            energy = self._get_energy()
            if energy is None:
                return None
            attr = source[len("energy_") :]
            # Map URL-style suffixes to model attribute names.
            attr_map = {
                "cumulative": "cumulative_energy_consumption",
                "nearest": "nearest_energy_consumption",
                "self_graph": "self_graph",
                "auto_model_graph": "auto_model_graph",
            }
            return getattr(energy, attr_map.get(attr, attr), None)
        if source.startswith("charging_schedule"):
            snap = self._snapshot()
            schedule = snap.charging_schedule if snap is not None else None
            if source == "charging_schedule":
                return schedule
            if schedule is None:
                return None
            attr = source[len("charging_schedule_") :]
            return getattr(schedule, attr, None)
        return None

    def _is_vehicle_on(self) -> bool:
        """Return True when the vehicle is on."""
        realtime = self._get_realtime()
        if realtime is None:
            return False
        return bool(realtime.is_vehicle_on)

    # ------------------------------------------------------------------
    # Command helpers
    # ------------------------------------------------------------------

    def _command_pin_error_message(self) -> str:
        """Return a user-facing error message for command PIN issues."""
        if self.coordinator.has_pin_configured:
            return (
                "Command PIN is invalid or cloud control is locked — "
                "reconfigure the integration to update your Control PIN"
            )
        return "Control PIN is not configured; set Control PIN to enable actions"

    #: Seconds to wait after a successful action before forcing a poll.
    #: Long enough for the BYD cloud + T-Box to reflect the new physical
    #: state (windows in vent position, lock state, climate on, etc.) in
    #: the next realtime payload, short enough that the user sees the UI
    #: update without manually refreshing.
    _POST_ACTION_REFRESH_DELAY = 15

    #: Commands that cannot change HVAC state: their refresh skips
    #: ``getStatusNow``. Anything not listed refreshes HVAC, so a new
    #: command errs on the side of an extra call.
    _NO_HVAC_COMMANDS = frozenset(
        {
            "lock",
            "unlock",
            "flash_lights",
            "find_car",
            "close_windows",
            "open_windows",
            "open_trunk",
            "close_trunk",
        }
    )
    #: Commands whose refresh re-reads ``smartCharge/homePage``.
    _CHARGING_COMMANDS = frozenset({"battery_heat_on", "battery_heat_off"})

    async def _execute_car_command(
        self,
        coro: Any,
        *,
        command: str,
    ) -> None:
        """Execute a BydCar capability command with HA error handling.

        On :class:`BydRemoteControlError` (rejection / timeout / asleep car)
        the failure is surfaced as :class:`HomeAssistantError` — pyBYD has
        already rolled back the optimistic projection, so no fake state is
        shown.  Other failures are likewise re-raised as
        :class:`HomeAssistantError`.

        After a genuine success schedules a force-poll
        :attr:`_POST_ACTION_REFRESH_DELAY` seconds later so the UI catches
        up to the real vehicle state without the user pressing Force poll.
        """
        if not self.coordinator.has_operation_pin:
            raise HomeAssistantError(self._command_pin_error_message())
        schedule_refresh = False
        try:
            await coro
            schedule_refresh = True
        except BydRemoteControlError as exc:
            code = getattr(exc, "code", None)
            if code in ("timeout", "no_serial"):
                msg = (
                    f"{command}: the car didn't confirm the command "
                    "(it may be asleep or offline) — try again"
                )
            else:
                msg = f"{command}: the car rejected the command ({exc})"
            _LOGGER.warning(
                "%s command not confirmed: %s (code=%s)", command, exc, code
            )
            # pyBYD already rolled back the optimistic projection, so the
            # reported state stays honest; surface the failure to the user
            # instead of pretending it worked.
            raise HomeAssistantError(msg) from exc
        except BydControlPasswordError as exc:
            if exc.code == "5006":
                msg = "Cloud control temporarily locked by BYD — try again later"
            elif exc.code == "commands_disabled":
                msg = "Command access not verified — reconfigure your Control PIN"
            elif exc.code == "5005":
                msg = "Command PIN is wrong — reconfigure the integration"
            else:
                msg = f"Command PIN error: {exc}"
            _LOGGER.warning("%s command failed: %s (code=%s)", command, msg, exc.code)
            raise HomeAssistantError(msg) from exc
        except BydEndpointNotSupportedError as exc:
            msg = "This command is not supported by your vehicle"
            _LOGGER.warning("%s command blocked: %s", command, exc)
            raise HomeAssistantError(msg) from exc
        except Exception as exc:  # noqa: BLE001
            raise HomeAssistantError(str(exc)) from exc
        if schedule_refresh:
            self._schedule_post_action_refresh(command)

    def _schedule_post_action_refresh(self, command: str) -> None:
        """Schedule a one-shot force-poll after a successful command.

        Run as a fire-and-forget timer; a failure to refresh logs at
        debug and does not propagate — the next regular poll will catch
        up anyway.
        """

        async def _refresh(_now: Any) -> None:
            try:
                await self.coordinator.async_force_refresh(
                    hvac=command not in self._NO_HVAC_COMMANDS,
                    charging=command in self._CHARGING_COMMANDS,
                )
                _LOGGER.debug("Post-action refresh fired for command=%s", command)
            except Exception:  # noqa: BLE001
                _LOGGER.debug(
                    "Post-action refresh failed for command=%s",
                    command,
                    exc_info=True,
                )

        async_call_later(self.hass, self._POST_ACTION_REFRESH_DELAY, _refresh)


class BydActionEntity(BydVehicleEntity):
    """Base for action entities requiring a verified Control PIN."""

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Gate default enabled state by whether a PIN is configured.

        Uses ``has_pin_configured`` (config-level check) so entities are
        *registered* when a PIN exists, even if verification has not yet
        succeeded.  The runtime gate (``has_operation_pin``) prevents
        commands from actually executing when verification failed.
        """
        enabled_default = getattr(self, "_attr_entity_registry_enabled_default", None)
        if enabled_default is None:
            description = getattr(self, "entity_description", None)
            enabled_default = getattr(
                description,
                "entity_registry_enabled_default",
                True,
            )
        return bool(enabled_default) and self.coordinator.has_pin_configured

    def _ensure_action_allowed(self) -> None:
        """Raise when actions are attempted without a verified Control PIN."""
        if not self.coordinator.has_operation_pin:
            raise HomeAssistantError(self._command_pin_error_message())

    async def _async_running_setpoint(self, car: Any) -> float:
        """Target temperature of the running session, read again if unknown.

        Every climate command carries a temperature, so changing another
        setting without knowing it would overwrite the user's choice.
        """

        def _reported() -> float | None:
            hvac = self._get_hvac_status()
            temp = hvac.main_setting_temp_new if hvac is not None else None
            temp_min, temp_max = car.hvac.temp_range
            if temp is None or not temp_min <= temp <= temp_max:
                return None
            return float(temp)

        temp = _reported()
        if temp is None:
            try:
                await car.update_hvac()
            except (BydApiError, BydTransportError) as exc:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="climate_read_failed",
                    translation_placeholders={"error": str(exc)},
                ) from exc
            self.coordinator.async_set_updated_data(car.state)
            temp = _reported()
        if temp is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="climate_setpoint_unknown"
            )
        return temp


class BydClimateSettingEntity(BydActionEntity):
    """Base for a climate setting that is live while climate is running.

    Subclasses must set ``_climate_duration``.
    """

    _climate_duration: int

    async def _change_running_climate(self, **settings: Any) -> None:
        """Resend the running session with *settings* changed.

        This restarts the session and its auto-off timer, as the BYD app does.
        """
        self._ensure_action_allowed()
        car = self.coordinator.car
        if car is None:
            raise HomeAssistantError("The vehicle is not ready yet, try again")
        temp = await self._async_running_setpoint(car)
        await self._execute_car_command(
            car.hvac.start(
                temperature=temp, duration=self._climate_duration, **settings
            ),
            command="start_climate",
        )
