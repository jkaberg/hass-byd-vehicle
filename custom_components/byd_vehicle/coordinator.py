"""Data coordinators for BYD Vehicle."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, perf_counter
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from pybyd import (
    DEFAULT_TEMP_OFFSET_C,
    BydApiError,
    BydAuthenticationError,
    BydCar,
    BydClient,
    BydControlPasswordError,
    BydDataUnavailableError,
    BydEndpointNotSupportedError,
    BydRateLimitError,
    BydRemoteControlError,
    BydSessionExpiredError,
    BydStandbyScheduleError,
    BydTransportError,
    CommandAckEvent,
    CommandLifecycleEvent,
    NotificationCategory,
    VehicleSnapshot,
)
from pybyd.config import BydConfig, DeviceProfile
from pybyd.models.maintenance import MaintenanceHistory
from pybyd.models.message_center import VehicleMsgItemInfo
from pybyd.models.ota import OtaUpgradeInfo
from pybyd.models.standby import (
    StandbyPlan,
    StandbyPlanCommand,
    StandbyPlanList,
    StandbySchedule,
)
from pybyd.models.vehicle import Vehicle

from .const import (
    CONF_BASE_URL,
    CONF_CONTROL_PIN,
    CONF_COUNTRY_CODE,
    CONF_DEBUG_DUMPS,
    CONF_DEVICE_PROFILE,
    CONF_INBOX_NOTIFICATIONS,
    CONF_LANGUAGE,
    CONF_MQTT_ENABLED,
    DEFAULT_DEBUG_DUMPS,
    DEFAULT_INBOX_NOTIFICATIONS,
    DEFAULT_LANGUAGE,
    DEFAULT_MQTT_ENABLED,
    DOMAIN,
)
from .last_readings import LastReadings
from .plans import async_warm_plan_zones

_LOGGER = logging.getLogger(__name__)

_HA_EVENT_COMMAND_LIFECYCLE: str = f"{DOMAIN}_command_lifecycle"

_AUTH_ERRORS = (BydAuthenticationError, BydSessionExpiredError)
# "Network busy": the login was refused, but not because of the credentials.
_LOGIN_BUSY_CODES = frozenset({"1008", "1033"})
# BYD cloud rejects GPS calls with this code while location access is off in
# the BYD app's Privacy settings. A fresh login alone does not clear it.
_LOCATION_PERMISSION_CODE = "8002"

_CAPABILITY_GUEST_PERMISSION: dict[str, str] = {
    "lock": "21",
    "unlock": "21",
    "climate": "21",
    "car_on": "21",
    "steering_wheel_heat": "21",
    "driver_seat_heat": "21",
    "driver_seat_ventilation": "21",
    "passenger_seat_heat": "21",
    "passenger_seat_ventilation": "21",
    "rear_left_seat_heat": "21",
    "rear_right_seat_heat": "21",
    "rear_left_seat_ventilation": "21",
    "rear_right_seat_ventilation": "21",
    "find_car": "21",
    "flash_lights": "21",
    "close_windows": "21",
    "open_windows": "21",
    "open_trunk": "21",
    "close_trunk": "21",
    "one_click_shutdown": "21",
    "scheduled_departure": "21",
    "location": "31",
    "start_charge": "41",
    "stop_charge": "41",
    "battery_heat": "43",
}


def _vehicle_has_guest_permission(vehicle: Any, code: str) -> bool:
    """Return whether *vehicle* allows guest permission *code*."""
    if vehicle is None or not getattr(vehicle, "is_shared", False):
        return True
    has_perm_fn = getattr(vehicle, "has_permission", None)
    if callable(has_perm_fn):
        return bool(has_perm_fn(code))
    raw_ranges = list(getattr(vehicle, "range_detail_list", None) or [])
    if not raw_ranges:
        return True
    ranges = list(raw_ranges)
    while ranges:
        item = ranges.pop()
        if str(getattr(item, "code", "")) == code:
            return True
        children = getattr(item, "children", None)
        if children:
            ranges.extend(children)
    return False


# The inbox is account-wide, so one fetch serves every vehicle on the entry.
_INBOX_FETCH_INTERVAL = timedelta(minutes=15)
_PLAN_FETCH_INTERVAL = timedelta(minutes=30)
# firmware versions change a few times a year
_OTA_FETCH_INTERVAL = timedelta(hours=6)
_MAINTENANCE_FETCH_INTERVAL = timedelta(hours=6)
_INBOX_STORE_VERSION = 1
_RECOVERABLE_ERRORS = (
    BydApiError,
    BydTransportError,
    BydRateLimitError,
    BydEndpointNotSupportedError,
)


def _translate_auth_error(exc: BydAuthenticationError) -> HomeAssistantError:
    """Return the error Home Assistant expects for a failed login.

    ``ConfigEntryAuthFailed`` stops polling and asks for new credentials, so a
    busy cloud must not end up there.
    """
    if str(exc.code) in _LOGIN_BUSY_CODES:
        return UpdateFailed(str(exc))
    return ConfigEntryAuthFailed(str(exc))


def _merge_schedule(charge: Any, updates: dict[str, Any]) -> dict[str, Any] | None:
    """Apply *updates* to the schedule read from the car.

    Returns the ``save_charging_schedule`` arguments, or ``None`` when a part
    of the schedule is neither read nor given. Never fills in a guess.
    """

    def _value(key: str, attr: str) -> Any:
        if key in updates:
            return updates[key]
        return getattr(charge, attr, None)

    enabled = _value("enabled", "status")
    start = _value("start_time", "start_time")
    charge_way = _value("pattern", "charge_way")
    to_full = _value("charge_to_full", "charge_until_full")
    end = _value("end_time", "end_time")
    if enabled is None or start is None or charge_way is None or to_full is None:
        return None
    if not to_full and end is None:
        return None
    return {
        "start_charge_time": start.strftime("%H:%M"),
        "end_charge_time": "full" if to_full else end.strftime("%H:%M"),
        "charge_way": charge_way,
        "enabled": enabled,
    }


class BydApi:
    """Thin wrapper around the pybyd client.

    Manages client lifecycle, exception translation, MQTT callback wiring,
    and debug dump writing.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, session: Any) -> None:
        self._hass = hass
        self._entry = entry
        self._http_session = session
        time_zone = hass.config.time_zone or "UTC"
        device = DeviceProfile(**entry.data[CONF_DEVICE_PROFILE])
        self._config = BydConfig(
            username=entry.data["username"],
            password=entry.data["password"],
            base_url=entry.data[CONF_BASE_URL],
            country_code=entry.data.get(CONF_COUNTRY_CODE, "NL"),
            language=entry.data.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
            time_zone=time_zone,
            device=device,
            control_pin=entry.data.get(CONF_CONTROL_PIN) or None,
            mqtt_enabled=entry.options.get(CONF_MQTT_ENABLED, DEFAULT_MQTT_ENABLED),
        )
        self._client: BydClient | None = None
        self._commands_enabled: bool = False
        self._commands_failed_reason: str | None = None
        self._verified_vin: str | None = None
        self._debug_dumps_enabled = entry.options.get(
            CONF_DEBUG_DUMPS,
            DEFAULT_DEBUG_DUMPS,
        )
        self._debug_dump_dir = Path(hass.config.path(".storage/byd_vehicle_debug"))
        self._coordinators: dict[str, BydDataUpdateCoordinator] = {}
        self._inbox_enabled: bool = entry.options.get(
            CONF_INBOX_NOTIFICATIONS,
            DEFAULT_INBOX_NOTIFICATIONS,
        )
        self._inbox_store: Store[list[str]] | None = None
        self._inbox_lock = asyncio.Lock()
        self._inbox_messages: list[VehicleMsgItemInfo] = []
        self._inbox_fetched_at: datetime | None = None
        self._inbox_seen_ids: set[str] | None = None
        self._gps_coordinators: dict[str, BydGpsUpdateCoordinator] = {}
        _LOGGER.debug(
            "BYD API initialized: entry_id=%s, region=%s, language=%s, mqtt=%s",
            entry.entry_id,
            entry.data[CONF_BASE_URL],
            entry.data.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
            self._config.mqtt_enabled,
        )

    # ------------------------------------------------------------------
    # Debug dumps
    # ------------------------------------------------------------------

    def _write_debug_dump(self, category: str, payload: dict[str, Any]) -> None:
        if not self._debug_dumps_enabled:
            return
        try:
            self._debug_dump_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%S%fZ")
            file_path = self._debug_dump_dir / f"{timestamp}_{category}.json"
            file_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Failed to write BYD debug dump.", exc_info=True)

    async def _async_write_debug_dump(
        self,
        category: str,
        payload: dict[str, Any],
    ) -> None:
        await self._hass.async_add_executor_job(
            self._write_debug_dump, category, payload
        )

    # ------------------------------------------------------------------
    # pyBYD callbacks
    # ------------------------------------------------------------------

    def _handle_mqtt_event(
        self, event: str, vin: str, respond_data: dict[str, Any]
    ) -> None:
        """Handle generic MQTT events from pyBYD."""
        if self._debug_dumps_enabled:
            dump: dict[str, Any] = {
                "vin": vin,
                "mqtt_event": event,
                "respond_data": respond_data,
            }
            self._hass.async_create_task(
                self._async_write_debug_dump(f"mqtt_{event}", dump)
            )

    def _handle_command_ack(self, ack: CommandAckEvent) -> None:
        """Process a structured command ACK from pyBYD (diagnostics)."""
        _LOGGER.debug(
            "Command ack received: vin=%s serial=%s correlated=%s success=%s result=%s",
            ack.vin[-6:] if ack.vin else "-",
            ack.request_serial,
            ack.is_correlated,
            ack.success,
            ack.result,
        )

    def _handle_command_lifecycle(self, event: CommandLifecycleEvent) -> None:
        """Handle pyBYD-owned command lifecycle events."""
        payload: dict[str, Any] = {
            "vin": event.vin,
            "request_serial": event.request_serial,
            "status": event.status.value,
            "reason": event.reason,
            "command": event.command,
            "timestamp": event.timestamp,
        }
        if event.ack is not None:
            payload["ack_success"] = event.ack.success
            payload["ack_result"] = event.ack.result

        self._hass.bus.async_fire(_HA_EVENT_COMMAND_LIFECYCLE, payload)

        _LOGGER.debug(
            "Command lifecycle event: vin=%s serial=%s status=%s reason=%s",
            event.vin[-6:] if event.vin else "-",
            event.request_serial,
            event.status.value,
            event.reason,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def register_coordinators(
        self,
        coordinators: dict[str, BydDataUpdateCoordinator],
        gps_coordinators: dict[str, BydGpsUpdateCoordinator],
    ) -> None:
        """Register coordinators (used by on_state_changed)."""
        self._coordinators = coordinators
        self._gps_coordinators = gps_coordinators

    @property
    def config(self) -> BydConfig:
        return self._config

    @property
    def commands_enabled(self) -> bool:
        """Return True when command access has been verified."""
        return self._commands_enabled

    @property
    def commands_failed_reason(self) -> str | None:
        """Return the failure code from the last verify attempt, or None."""
        return self._commands_failed_reason

    @property
    def debug_dumps_enabled(self) -> bool:
        return self._debug_dumps_enabled

    async def async_write_debug_dump(
        self, category: str, payload: dict[str, Any]
    ) -> None:
        await self._async_write_debug_dump(category, payload)

    async def async_shutdown(self) -> None:
        await self._invalidate_client()

    async def async_verify_commands(self, vin: str) -> bool:
        """Verify the control PIN and enable remote commands.

        Returns ``True`` when verification succeeded, ``False`` otherwise.
        On failure the error code is stored in :attr:`commands_failed_reason`
        and a warning is logged.  Does **not** raise.
        """
        if not self._config.control_pin:
            _LOGGER.debug("No control PIN configured — skipping command verification")
            return False

        client = await self._ensure_client()
        try:
            await client.verify_command_access(vin)
        except BydControlPasswordError as exc:
            self._commands_enabled = False
            self._commands_failed_reason = exc.code
            if exc.code == "5006":
                _LOGGER.warning(
                    "BYD cloud control is temporarily locked; "
                    "command actions disabled (code=%s)",
                    exc.code,
                )
            else:
                _LOGGER.warning(
                    "Command PIN is wrong, disabled command actions (code=%s)",
                    exc.code,
                )
            return False
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "Command access verification failed unexpectedly; "
                "command actions disabled",
                exc_info=True,
            )
            self._commands_enabled = False
            self._commands_failed_reason = "verify_error"
            return False

        self._commands_enabled = True
        self._commands_failed_reason = None
        self._verified_vin = vin
        _LOGGER.info("Command access verified — remote control actions enabled")
        return True

    async def _ensure_client(self) -> BydClient:
        if self._client is None:
            _LOGGER.debug(
                "Creating new pyBYD client: entry_id=%s",
                self._entry.entry_id,
            )
            self._client = BydClient(
                self._config,
                session=self._http_session,
                on_mqtt_event=self._handle_mqtt_event,
                on_command_ack=self._handle_command_ack,
                on_command_lifecycle=self._handle_command_lifecycle,
            )
            await self._client.async_start()

            # Re-verify command access after client recreation.
            if self._verified_vin is not None and self._config.control_pin:
                await self.async_verify_commands(self._verified_vin)
        return self._client

    async def _invalidate_client(self) -> None:
        if self._client is not None:
            _LOGGER.debug(
                "Invalidating pyBYD client: entry_id=%s",
                self._entry.entry_id,
            )
            try:
                await self._client.async_close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
            self._commands_enabled = False
            # BydCar instances are bound to the closed client; drop them so
            # the next refresh fetches cars from the fresh client.
            for coordinator in self._coordinators.values():
                coordinator._car = None

    @property
    def inbox_enabled(self) -> bool:
        """Return whether BYD inbox messages are surfaced in Home Assistant."""
        return self._inbox_enabled

    @property
    def inbox_messages(self) -> list[VehicleMsgItemInfo]:
        """Return the last fetched unread inbox messages, newest first."""
        return self._inbox_messages

    async def async_refresh_inbox(self) -> None:
        """Fetch the account inbox and notify about messages not seen before.

        Runs at most once per ``_INBOX_FETCH_INTERVAL``. Seen message ids are
        persisted so a restart doesn't re-notify messages still unread in
        the app.
        """
        if not self._inbox_enabled:
            return
        async with self._inbox_lock:
            now = datetime.now(tz=UTC)
            if (
                self._inbox_fetched_at is not None
                and now - self._inbox_fetched_at < _INBOX_FETCH_INTERVAL
            ):
                return
            if self._inbox_store is None:
                self._inbox_store = Store(
                    self._hass,
                    _INBOX_STORE_VERSION,
                    f"{DOMAIN}_inbox_{self._entry.entry_id}",
                )
                stored = await self._inbox_store.async_load()
                self._inbox_seen_ids = set(stored or [])
            seen_ids = self._inbox_seen_ids or set()

            async def _fetch(client: BydClient) -> list[VehicleMsgItemInfo]:
                return await client.get_notifications(NotificationCategory.VEHICLE)

            # Set before the call so a failing endpoint backs off too.
            self._inbox_fetched_at = now
            messages: list[VehicleMsgItemInfo] = await self.async_call(
                _fetch, command="inbox"
            )

            current_ids = {str(message.message_id) for message in messages}
            new_messages = [
                message
                for message in messages
                if str(message.message_id) not in seen_ids
            ]
            for message in new_messages:
                persistent_notification.async_create(
                    self._hass,
                    message.content or message.title or "New BYD vehicle message",
                    title=f"BYD: {message.title or 'Vehicle message'}",
                    notification_id=(
                        f"{DOMAIN}_{self._entry.entry_id}_message_{message.message_id}"
                    ),
                )
            if new_messages:
                _LOGGER.debug(
                    "Published %d new BYD inbox notification(s)", len(new_messages)
                )
            # Only unread ids can come back, so older ones are dropped.
            if current_ids != seen_ids:
                self._inbox_seen_ids = current_ids
                await self._inbox_store.async_save(sorted(current_ids))

            epoch = datetime.min.replace(tzinfo=UTC)
            self._inbox_messages = sorted(
                messages,
                key=lambda message: message.push_time or epoch,
                reverse=True,
            )

    async def async_get_car(self, vin: str, vehicle: Vehicle) -> BydCar:
        """Obtain a ``BydCar`` aggregate for *vin*.

        The ``on_state_changed`` callback triggers coordinator updates
        so that HA entities re-render immediately on any state change
        (including MQTT push and post-command projections).
        """
        client = await self._ensure_client()

        def _on_state_changed(changed_vin: str, snapshot: VehicleSnapshot) -> None:
            coordinator = self._coordinators.get(changed_vin)
            if coordinator is not None:
                coordinator._async_handle_state_push(snapshot)
            gps_coordinator = self._gps_coordinators.get(changed_vin)
            if gps_coordinator is not None:
                gps_coordinator._async_handle_state_push(snapshot)

        try:
            return await client.get_car(
                vin,
                vehicle=vehicle,
                on_state_changed=_on_state_changed,
            )
        except _AUTH_ERRORS as exc:
            raise _translate_auth_error(exc) from exc
        except (BydApiError, BydTransportError) as exc:
            raise UpdateFailed(str(exc)) from exc

    async def async_call(
        self,
        handler: Any,
        *,
        vin: str | None = None,
        command: str | None = None,
    ) -> Any:
        """Execute a raw pyBYD call with error translation.

        Handles session expiry (re-auth), transport errors, rate limits,
        and authentication failures.  Used during initial setup and by
        the GPS coordinator.
        """
        call_started = perf_counter()
        _LOGGER.debug(
            "BYD API call started: entry_id=%s, vin=%s, command=%s",
            self._entry.entry_id,
            vin[-6:] if vin else "-",
            command or "-",
        )
        try:
            client = await self._ensure_client()
            result = await handler(client)
            _LOGGER.debug(
                "BYD API call succeeded: entry_id=%s, vin=%s, "
                "command=%s, duration_ms=%.1f",
                self._entry.entry_id,
                vin[-6:] if vin else "-",
                command or "-",
                (perf_counter() - call_started) * 1000,
            )
            return result
        except BydSessionExpiredError:
            await self._invalidate_client()
            try:
                client = await self._ensure_client()
                return await handler(client)
            except (
                BydSessionExpiredError,
                BydAuthenticationError,
            ) as retry_exc:
                raise _translate_auth_error(retry_exc) from retry_exc
            except (BydApiError, BydTransportError) as retry_exc:
                raise UpdateFailed(str(retry_exc)) from retry_exc
            except Exception as retry_exc:  # noqa: BLE001
                raise UpdateFailed(str(retry_exc)) from retry_exc
        except BydControlPasswordError as exc:
            self._commands_enabled = False
            self._commands_failed_reason = exc.code
            if exc.code == "5006":
                _LOGGER.warning(
                    "BYD cloud control is temporarily locked; "
                    "command actions disabled (code=%s)",
                    exc.code,
                )
            else:
                _LOGGER.warning(
                    "Command PIN is wrong, disabled command actions (code=%s)",
                    exc.code,
                )
            raise UpdateFailed(
                "Control PIN rejected or cloud control temporarily locked"
            ) from exc
        except BydRateLimitError as exc:
            raise UpdateFailed(
                "Command rate limited by BYD cloud, please retry shortly"
            ) from exc
        except BydEndpointNotSupportedError as exc:
            raise UpdateFailed("Feature not supported for this vehicle/region") from exc
        except BydTransportError as exc:
            await self._invalidate_client()
            raise UpdateFailed(str(exc)) from exc
        except BydAuthenticationError as exc:
            raise _translate_auth_error(exc) from exc
        except BydStandbyScheduleError:
            # input the user can fix, the plan services turn it into an error
            raise
        except BydApiError as exc:
            raise UpdateFailed(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "BYD API call failed: entry_id=%s, vin=%s, command=%s, "
                "duration_ms=%.1f, error=%s",
                self._entry.entry_id,
                vin[-6:] if vin else "-",
                command or "-",
                (perf_counter() - call_started) * 1000,
                type(exc).__name__,
            )
            raise


class _ReschedulingCoordinator(DataUpdateCoordinator[VehicleSnapshot]):
    """DataUpdateCoordinator that can bring its pending refresh forward.

    DataUpdateCoordinator only reads ``update_interval`` when it schedules the
    next refresh, so a shorter interval otherwise waits out the old one (eg
    3600 s cut to 120 s still polls up to an hour later).
    """

    _refresh_due: float | None = None

    _vin: str
    # Set by async_setup_entry before the first refresh.
    last_readings: LastReadings | None = None

    @property
    def display_data(self) -> VehicleSnapshot | None:
        """Snapshot for sensors, with gaps filled from the last readings.

        Only for showing values. Anything that decides what to send to the
        car must read ``data``.
        """
        if self.last_readings is None:
            return self.data
        return self.last_readings.fill(self._vin, self.data)

    @callback
    def _schedule_refresh(self) -> None:
        """Schedule a refresh and remember when it is due."""
        # _retry_after is missing on older Home Assistant versions.
        retry_after = getattr(self, "_retry_after", None)
        delay = (
            retry_after if retry_after is not None else self._update_interval_seconds
        )
        super()._schedule_refresh()
        if self._unsub_refresh is None or delay is None:
            self._refresh_due = None
        else:
            # Same sum as DataUpdateCoordinator._schedule_refresh.
            self._refresh_due = int(self.hass.loop.time()) + self._microsecond + delay

    def _bring_pending_refresh_forward(self, kind: str, vin: str) -> None:
        """Reschedule the pending refresh if the current interval makes it sooner.

        It is never pushed back: a longer or unchanged interval applies from
        the next refresh, as before.  A running refresh schedules the next one
        itself.
        """
        interval = self._update_interval_seconds
        due = self._refresh_due
        if interval is None or due is None or self._unsub_refresh is None:
            return
        if int(self.hass.loop.time()) + self._microsecond + interval >= due:
            return
        _LOGGER.debug(
            "Pending %s refresh brought forward: vin=%s, interval=%ss",
            kind,
            vin[-6:],
            int(interval),
        )
        self._schedule_refresh()


class BydDataUpdateCoordinator(_ReschedulingCoordinator):
    """Coordinator for telemetry + HVAC updates for a single VIN.

    Holds a ``BydCar`` reference (set after first refresh).
    ``_async_update_data()`` calls ``car.update_realtime()`` and
    conditionally ``car.update_hvac()``, then returns ``car.state``.
    Receives state-change callbacks from the state engine, which
    trigger ``async_set_updated_data(car.state)``.
    Retains ``_should_fetch_hvac()`` as consumer-side optimisation.

    When realtime transitions from ON -> OFF, performs a final HVAC
    reconcile immediately and schedules one delayed retry to avoid stale
    HVAC/seat states when the vehicle powers down.
    """

    _HVAC_FINAL_RECONCILE_RETRY_DELAY_SECONDS = 60

    # While the car is parked and charging below this battery power (W),
    # the session is treated as AC slow charging: SoC rises ~1% every
    # 5-30 min, so polling at the configured interval mostly returns
    # unchanged data.  The threshold sits above 11 kW three-phase AC
    # wallboxes (the on-board charger limit on most BYD models) and
    # below DC fast charging.  A DC session tapering below it is slowed
    # too, which is fine: SoC rises just as slowly there.
    _AC_SLOW_CHARGE_THRESHOLD_W = 12000.0
    _AC_SLOW_CHARGE_MULTIPLIER = 4
    # Never stretch the interval past this while charging, and never
    # make it shorter than what the user configured.
    _AC_SLOW_CHARGE_MAX_INTERVAL = timedelta(minutes=20)

    # Override parent annotations: ``data`` is None until first refresh,
    # and we assign ``update_interval = None`` to pause polling (HA
    # accepts None at runtime; the stub doesn't mark it Optional).
    data: VehicleSnapshot | None
    update_interval: timedelta | None

    def __init__(
        self,
        hass: HomeAssistant,
        api: BydApi,
        vehicle: Vehicle,
        vin: str,
        poll_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_telemetry_{vin[-6:]}",
            update_interval=timedelta(seconds=poll_interval),
        )
        self._api = api
        self._vehicle = vehicle
        self._vin = vin
        self._fixed_interval = timedelta(seconds=poll_interval)
        self._polling_enabled = True
        self._force_next_refresh = False
        # What a forced refresh re-reads besides realtime; narrowed for the
        # refresh after a command (see async_force_refresh)
        self._force_hvac = True
        self._force_charging = True
        # monotonic time of the last homePage read; a command refresh only
        # skips it while this is younger than the poll interval, since every
        # refresh restarts the poll timer and commands could starve it
        self._charging_fetched_at: float | None = None
        self._car: BydCar | None = None
        # survives _invalidate_client dropping _car, so entity setup right
        # after a GPS 8002 reset still sees the capabilities (#232)
        self._capabilities: Any = None
        self._realtime_endpoint_unsupported: bool = False
        # ``getEnergyConsumption`` returns ``code=1001`` on several VINs
        # (notably the Sealion 7 EU trim).  pyBYD translates that to
        # ``BydEndpointNotSupportedError``; we record it here so the
        # service handler only logs the warning once instead of on
        # every press of the fetch button.
        self._energy_endpoint_unsupported: bool = False
        self._standby_plans: StandbyPlanList | None = None
        self._standby_plans_supported: bool | None = None
        self._ota: OtaUpgradeInfo | None = None
        self._ota_supported: bool | None = None
        self._ota_fetched_at: datetime | None = None
        self._ota_probe = asyncio.Lock()
        self._maintenance: MaintenanceHistory | None = None
        self._maintenance_supported: bool | None = None
        self._maintenance_fetched_at: datetime | None = None
        self._maintenance_probe = asyncio.Lock()
        self._standby_plans_fetched_at: datetime | None = None
        self._cancel_hvac_final_retry: CALLBACK_TYPE | None = None
        # Vehicle-on as last seen by either the poll or the MQTT push path.
        # Kept here rather than read from self.data so an ON->OFF change is
        # seen once, whichever path delivers it first.
        self._last_vehicle_on: bool = False
        self._refresh_active: bool = False
        # Set when ON->OFF is seen mid-refresh; that refresh's own HVAC step
        # then does the immediate reconcile.
        self._hvac_reconcile_due: bool = False
        self.update_pending: bool = False
        self._debounce_timer: CALLBACK_TYPE | None = None
        self._pending_schedule_updates: dict[str, Any] = {}
        # Air source for the next remote climate start: True = fresh (outside) air,
        # False = recirculate (BYD's default).  Set by the fresh-air switch.
        self.climate_fresh_air: bool = False
        # Vents and compressor picked while climate is off, for the next
        # start only.  None = let the car decide.
        self.climate_wind_mode: int | None = None
        self.climate_compressor: bool | None = None

    # ------------------------------------------------------------------
    # State-engine push
    # ------------------------------------------------------------------

    @callback
    def _async_handle_state_push(self, snapshot: VehicleSnapshot) -> None:
        """Update from a state-engine push and reset next poll from this update."""
        if self.last_readings is not None:
            self.last_readings.async_update(self._vin, snapshot)
        previous_snapshot = self.data
        self._schedule_hvac_final_reconcile_if_needed(snapshot)
        self._apply_charge_cadence(snapshot)

        previous_timestamp = None
        if previous_snapshot is not None and previous_snapshot.realtime is not None:
            previous_timestamp = getattr(previous_snapshot.realtime, "timestamp", None)

        current_timestamp = None
        if snapshot.realtime is not None:
            current_timestamp = getattr(snapshot.realtime, "timestamp", None)

        if current_timestamp is not None and current_timestamp != previous_timestamp:
            self.async_set_updated_data(snapshot)
            return

        self.data = snapshot
        self.last_update_success = True
        self.async_update_listeners()

    @callback
    def _cancel_pending_hvac_final_retry(self) -> None:
        """Cancel any scheduled delayed HVAC final-reconcile retry."""
        if self._cancel_hvac_final_retry is not None:
            self._cancel_hvac_final_retry()
            self._cancel_hvac_final_retry = None

    @callback
    def _schedule_hvac_final_reconcile_if_needed(
        self,
        current_snapshot: VehicleSnapshot | None,
    ) -> None:
        """Schedule immediate + delayed HVAC reconcile on ON->OFF transition.

        Both the poll path and the MQTT push path call this. The transition
        is judged against ``_last_vehicle_on``, so it fires once per change.
        Mid-refresh the immediate reconcile is left to that refresh's HVAC
        step instead of fetching HVAC twice.
        """
        was_on = self._last_vehicle_on
        is_on = self._is_vehicle_on_from_snapshot(current_snapshot) is True
        self._last_vehicle_on = is_on

        if not was_on:
            return

        if is_on:
            self._cancel_pending_hvac_final_retry()
            return

        _LOGGER.debug(
            "Vehicle transitioned OFF, scheduling final HVAC reconcile: vin=%s",
            self._vin[-6:],
        )

        self._cancel_pending_hvac_final_retry()
        if self._refresh_active:
            self._hvac_reconcile_due = True
        else:
            self.hass.async_create_task(self._async_run_hvac_final_reconcile(attempt=1))

        @callback
        def _retry(_now: Any) -> None:
            self._cancel_hvac_final_retry = None
            self.hass.async_create_task(self._async_run_hvac_final_reconcile(attempt=2))

        self._cancel_hvac_final_retry = async_call_later(
            self.hass,
            self._HVAC_FINAL_RECONCILE_RETRY_DELAY_SECONDS,
            _retry,
        )

    async def _async_run_hvac_final_reconcile(self, *, attempt: int) -> None:
        """Run one HVAC reconcile attempt after an ON->OFF transition."""
        if not self._polling_enabled:
            _LOGGER.debug(
                "Skipping final HVAC reconcile (polling disabled): vin=%s, attempt=%s",
                self._vin[-6:],
                attempt,
            )
            return

        car = self._car
        if car is None:
            return

        _LOGGER.debug(
            "Running final HVAC reconcile: vin=%s, attempt=%s",
            self._vin[-6:],
            attempt,
        )

        try:
            await car.update_hvac()
        except _RECOVERABLE_ERRORS as exc:
            # a rejected login included: the next poll starts the reauth
            _LOGGER.debug(
                "Final HVAC reconcile failed: vin=%s, attempt=%s, error=%s",
                self._vin,
                attempt,
                exc,
            )

        snapshot = car.state
        if snapshot.hvac is not None:
            self.async_set_updated_data(snapshot)

    @property
    def car(self) -> BydCar | None:
        """Return the ``BydCar`` instance if available."""
        return self._car

    @property
    def vehicle(self) -> Vehicle:
        return self._vehicle

    @property
    def has_pin_configured(self) -> bool:
        """Return True when a non-empty control PIN exists in config."""
        pin = self._api.config.control_pin
        return isinstance(pin, str) and bool(pin.strip())

    @property
    def has_operation_pin(self) -> bool:
        """Return True when a PIN is configured **and** command access verified."""
        return self.has_pin_configured and self._api.commands_enabled

    @property
    def inbox_enabled(self) -> bool:
        """Return whether BYD inbox messages are surfaced."""
        return self._api.inbox_enabled

    @property
    def inbox_messages(self) -> list[VehicleMsgItemInfo]:
        """Return the account's unread inbox messages, newest first."""
        return self._api.inbox_messages

    @property
    def vin(self) -> str:
        return self._vin

    @staticmethod
    def _is_vehicle_on_from_snapshot(
        snapshot: VehicleSnapshot | None,
    ) -> bool | None:
        if snapshot is None or snapshot.realtime is None:
            return None
        return snapshot.realtime.is_vehicle_on

    @property
    def is_vehicle_on(self) -> bool:
        return self._is_vehicle_on_from_snapshot(self.data) is True

    def guest_has_permission(self, code: str) -> bool:
        """Return whether the account holds guest permission *code* for this vehicle."""
        return _vehicle_has_guest_permission(getattr(self, "_vehicle", None), code)

    def capability_available(self, capability_key: str) -> bool:
        """Return capability availability from pyBYD and guest permissions.

        Missing capability metadata is treated as unavailable.
        """
        req_perm = _CAPABILITY_GUEST_PERMISSION.get(capability_key)
        if req_perm is not None and not self.guest_has_permission(req_perm):
            return False
        capabilities = self._known_capabilities()
        if capabilities is None:
            return False
        value = getattr(capabilities, capability_key, None)
        return bool(value)

    def _known_capabilities(self) -> Any:
        """Capabilities of the current car, else the last ones seen."""
        car = getattr(self, "_car", None)
        capabilities = getattr(car, "capabilities", None) if car is not None else None
        if capabilities is not None:
            return capabilities
        return getattr(self, "_capabilities", None)

    def capability_supported(
        self, capability_key: str, *, guest_gated: bool = True
    ) -> bool:
        """Return True unless pyBYD explicitly marks *capability_key* False.

        Used for read-only sensors and settings so vehicles without
        ``latest_config`` metadata (or a failed fetch at startup) keep their
        entities, while vehicles whose ``latest_config`` explicitly omits a
        capability, or a guest without the permission, skip them.

        Guest permissions guard commands, so read-only state passes
        ``guest_gated=False`` to stay visible to guests without control (#248).
        """
        req_perm = _CAPABILITY_GUEST_PERMISSION.get(capability_key)
        if (
            guest_gated
            and req_perm is not None
            and not self.guest_has_permission(req_perm)
        ):
            return False
        capabilities = self._known_capabilities()
        if capabilities is None:
            return True
        return getattr(capabilities, capability_key, None) is not False

    def _should_fetch_hvac(
        self,
        snapshot: VehicleSnapshot | None,
        *,
        force: bool = False,
    ) -> bool:
        """Decide whether HVAC data should be fetched."""
        if force:
            return True
        if snapshot is not None and snapshot.hvac is None:
            return True
        if self._is_vehicle_on_from_snapshot(snapshot) is True:
            return True
        if snapshot is None:
            return False
        # a climate plan or remote start runs the A/C with the car off
        # (pyBYD #20, #91), and only realtime's airRunState shows it
        if snapshot.realtime is not None and snapshot.realtime.is_ac_running:
            return True
        # once more after it stops, so the climate entity sees it off
        return snapshot.hvac is not None and snapshot.hvac.is_ac_on

    async def _async_update_data(self) -> VehicleSnapshot:
        """Fetch telemetry + conditional HVAC and return car.state."""
        _LOGGER.debug("Telemetry refresh started: vin=%s", self._vin[-6:])
        force = self._force_next_refresh
        self._force_next_refresh = False
        force_hvac, force_charging = self._force_hvac, self._force_charging
        self._force_hvac = self._force_charging = True

        if self.update_pending:
            _LOGGER.debug(
                "Skipping telemetry refresh due to pending schedule update: vin=%s",
                self._vin[-6:],
            )
            if self.data is not None:
                return self.data
            return VehicleSnapshot(vehicle=self._vehicle)

        if not self._polling_enabled and not force:
            if self.data is not None:
                return self.data
            return VehicleSnapshot(vehicle=self._vehicle)

        if self._car is None:
            self._car = await self._api.async_get_car(self._vin, self._vehicle)
            self._capabilities = getattr(self._car, "capabilities", None)

        self._refresh_active = True
        try:
            return await self._async_refresh_car(
                self._car,
                force_hvac=force and force_hvac,
                skip_charging=force
                and not force_charging
                and self._charging_is_fresh(),
            )
        finally:
            self._refresh_active = False
            if self._hvac_reconcile_due:
                # ON->OFF arrived after this refresh's HVAC step
                self._hvac_reconcile_due = False
                self.hass.async_create_task(
                    self._async_run_hvac_final_reconcile(attempt=1)
                )

    def _charging_is_fresh(self) -> bool:
        """Whether homePage was read within the configured poll interval."""
        fetched_at = self._charging_fetched_at
        if fetched_at is None:
            return False
        return monotonic() - fetched_at < self._fixed_interval.total_seconds()

    async def _async_refresh_car(
        self,
        car: BydCar,
        *,
        force_hvac: bool,
        skip_charging: bool,
    ) -> VehicleSnapshot:
        """Run one telemetry refresh for *car* (body of ``_async_update_data``)."""
        # --- Realtime ---
        realtime_not_ready = False
        try:
            await car.update_realtime()
        except _AUTH_ERRORS as exc:
            raise _translate_auth_error(exc) from exc
        except BydEndpointNotSupportedError:
            if not self._realtime_endpoint_unsupported:
                _LOGGER.warning(
                    "Realtime HTTP endpoint not supported for vin=%s — "
                    "will rely on MQTT push (logged once only)",
                    self._vin,
                )
                self._realtime_endpoint_unsupported = True
        except BydDataUnavailableError as exc:
            # asleep car answering with an all-zero placeholder; last values stay
            _LOGGER.debug("Realtime not ready: vin=%s, error=%s", self._vin, exc)
            realtime_not_ready = True
        except _RECOVERABLE_ERRORS as exc:
            _LOGGER.warning(
                "Realtime fetch failed: vin=%s, error=%s",
                self._vin,
                exc,
            )

        # A push during update_realtime has already judged ON->OFF; this
        # covers the HTTP fallback, where no push arrives.
        self._schedule_hvac_final_reconcile_if_needed(car.state)

        # --- HVAC (conditional) ---
        reconcile_due = self._hvac_reconcile_due
        self._hvac_reconcile_due = False
        if self._should_fetch_hvac(car.state, force=force_hvac or reconcile_due):
            try:
                await car.update_hvac()
            except _AUTH_ERRORS as exc:
                raise _translate_auth_error(exc) from exc
            except _RECOVERABLE_ERRORS as exc:
                _LOGGER.warning(
                    "HVAC fetch failed: vin=%s, error=%s",
                    self._vin,
                    exc,
                )
        else:
            _LOGGER.debug(
                "HVAC fetch skipped: vin=%s, reason=vehicle_not_on",
                self._vin[-6:],
            )

        # --- Charging (Schedule & Live) ---
        if skip_charging:
            _LOGGER.debug(
                "Charging fetch skipped: vin=%s, reason=command_refresh",
                self._vin[-6:],
            )
        else:
            try:
                await car.update_charging()
                self._charging_fetched_at = monotonic()
            except _AUTH_ERRORS as exc:
                raise _translate_auth_error(exc) from exc
            except _RECOVERABLE_ERRORS as exc:
                _LOGGER.warning(
                    "Charging fetch failed: vin=%s, error=%s",
                    self._vin,
                    exc,
                )

        try:
            await self._api.async_refresh_inbox()
        except ConfigEntryAuthFailed:
            raise
        except HomeAssistantError as exc:
            _LOGGER.debug("Inbox fetch failed: vin=%s error=%s", self._vin[-6:], exc)

        await self._async_refresh_standby_plans()
        await self._async_refresh_ota()
        await self._async_refresh_maintenance()

        snapshot = car.state

        # Bail if we still have no realtime data at all. A car asleep at setup
        # has none yet and must not block setup until it wakes (#238).
        if (
            snapshot.realtime is None
            and not self._realtime_endpoint_unsupported
            and not realtime_not_ready
        ):
            raise UpdateFailed(
                f"Realtime state unavailable for {self._vin}; no data returned from API"
            )

        # Debug dump
        if self._api.debug_dumps_enabled:
            dump: dict[str, Any] = {"vin": self._vin, "sections": {}}
            if snapshot.realtime is not None:
                dump["sections"]["realtime"] = snapshot.realtime.model_dump(mode="json")
            if snapshot.hvac is not None:
                dump["sections"]["hvac"] = snapshot.hvac.model_dump(mode="json")
            self.hass.async_create_task(
                self._api.async_write_debug_dump("telemetry", dump)
            )

        self._apply_charge_cadence(snapshot)

        _LOGGER.debug(
            "Telemetry refresh succeeded: vin=%s, realtime=%s, hvac=%s",
            self._vin[-6:],
            snapshot.realtime is not None,
            snapshot.hvac is not None,
        )
        return snapshot

    # ------------------------------------------------------------------
    # Polling control
    # ------------------------------------------------------------------

    @classmethod
    def _is_ac_slow_charging(cls, snapshot: VehicleSnapshot | None) -> bool:
        """Whether the car is parked and charging below the AC threshold."""
        if snapshot is None or snapshot.realtime is None:
            return False
        realtime = snapshot.realtime
        if realtime.is_vehicle_on:
            return False
        # Several EU trims report ``chargingState=-1`` in realtime, so the
        # charging endpoint is checked too (same source as the plug sensor).
        charging = snapshot.charging
        is_charging = realtime.is_charging or (
            charging is not None and charging.is_charging
        )
        if not is_charging or realtime.gl is None:
            return False
        return abs(realtime.gl) < cls._AC_SLOW_CHARGE_THRESHOLD_W

    def _interval_for(self, snapshot: VehicleSnapshot | None) -> timedelta:
        """Return the poll interval to use for the given snapshot."""
        if not self._is_ac_slow_charging(snapshot):
            return self._fixed_interval
        slowed = min(
            self._fixed_interval * self._AC_SLOW_CHARGE_MULTIPLIER,
            self._AC_SLOW_CHARGE_MAX_INTERVAL,
        )
        return max(self._fixed_interval, slowed)

    @callback
    def _apply_charge_cadence(self, snapshot: VehicleSnapshot | None) -> None:
        """Slow polling down during AC charging, restore it afterwards."""
        if not self._polling_enabled:
            return
        interval = self._interval_for(snapshot)
        if interval != self.update_interval:
            _LOGGER.debug(
                "Poll interval changed: vin=%s, interval=%ss, ac_slow_charging=%s",
                self._vin[-6:],
                int(interval.total_seconds()),
                interval != self._fixed_interval,
            )
            self.update_interval = interval

    @property
    def polling_enabled(self) -> bool:
        return self._polling_enabled

    @property
    def poll_interval_seconds(self) -> int:
        """Return the configured telemetry poll interval in seconds."""
        return int(self._fixed_interval.total_seconds())

    def set_poll_interval(self, seconds: int) -> None:
        """Set telemetry poll interval in seconds."""
        self._fixed_interval = timedelta(seconds=seconds)
        if self._polling_enabled:
            self.update_interval = self._interval_for(self.data)
            self._bring_pending_refresh_forward("telemetry", self._vin)
        self.async_update_listeners()

    def set_polling_enabled(self, enabled: bool) -> bool:
        was_enabled = self._polling_enabled
        self._polling_enabled = bool(enabled)
        if not self._polling_enabled:
            self._cancel_pending_hvac_final_retry()
        self.update_interval = (
            self._interval_for(self.data) if self._polling_enabled else None
        )
        return not was_enabled and self._polling_enabled

    async def async_set_polling_enabled(self, enabled: bool) -> None:
        """Update polling state and resume scheduling when re-enabled."""
        if self.set_polling_enabled(enabled):
            await self.async_request_refresh()

    async def async_force_refresh(
        self, *, hvac: bool = True, charging: bool = True
    ) -> None:
        """Refresh now, re-reading HVAC and charging unless told not to.

        The refresh after a command passes ``hvac``/``charging`` False when
        the command cannot have changed them, saving those HTTP calls. HVAC
        is still read when the car is on or the A/C runs.
        """
        self._force_next_refresh = True
        self._force_hvac = hvac
        self._force_charging = charging
        await self.async_request_refresh()

    # ------------------------------------------------------------------
    # Service helpers — direct BydCar calls
    # ------------------------------------------------------------------

    async def async_fetch_realtime(self) -> None:
        """Service handler: fetch fresh realtime via BydCar."""
        if self._car is None:
            return
        try:
            result = await self._car.update_realtime()
            _LOGGER.info(
                "fetch_realtime result: vin=%s, payload=%s",
                self._vin[-6:],
                result,
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Service fetch_realtime failed: vin=%s, error=%s",
                self._vin,
                exc,
            )

    async def async_fetch_hvac(self) -> None:
        """Service handler: fetch fresh HVAC via BydCar."""
        if self._car is None:
            return
        try:
            result = await self._car.update_hvac()
            _LOGGER.info(
                "fetch_hvac result: vin=%s, payload=%s",
                self._vin[-6:],
                result,
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Service fetch_hvac failed: vin=%s, error=%s",
                self._vin,
                exc,
            )

    async def async_fetch_charging(self) -> None:
        """Service handler: refresh charging state + schedule from one homePage call.

        Hits ``/control/smartCharge/homePage`` once and updates both the
        live charging snapshot section (also pushed via MQTT) and the
        schedule section (HTTP-only).  Pushes the refreshed snapshot
        out so dependent sensors update immediately.
        """
        if self._car is None:
            return
        try:
            result = await self._car.update_charging()
            _LOGGER.info(
                "fetch_charging result: vin=%s, payload=%s",
                self._vin[-6:],
                result,
            )
            self.async_set_updated_data(self._car.state)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Service fetch_charging failed: vin=%s, error=%s",
                self._vin,
                exc,
            )

    @property
    def standby_plans(self) -> StandbyPlanList | None:
        """Last fetched climate plans, ``None`` before the first fetch."""
        return self._standby_plans

    @property
    def temp_offset(self) -> float:
        """°C offset of the car's climate scale (14 → 15-31 °C)."""
        car = self._car
        return car.hvac.temp_offset if car is not None else DEFAULT_TEMP_OFFSET_C

    async def async_get_standby_plans(self) -> StandbyPlanList | None:
        """Fetch the climate plans and cache them.

        Returns ``None`` when the cloud doesn't offer plans for this car
        (``1001``).  Other failures raise ``UpdateFailed``.
        """

        async def _handler(client: BydClient) -> StandbyPlanList | None:
            try:
                return await client.get_standby_plans(self._vin)
            except BydEndpointNotSupportedError:
                return None

        result: StandbyPlanList | None = await self._api.async_call(
            _handler, vin=self._vin, command="get_standby_plans"
        )
        self._standby_plans_fetched_at = datetime.now(UTC)
        self._standby_plans_supported = result is not None
        if result is not None:
            await async_warm_plan_zones(self.hass, result.plans)
            self._standby_plans = result
        return result

    async def _async_refresh_standby_plans(self) -> None:
        # piggybacks on the telemetry poll, plans change rarely
        if self._standby_plans_supported is False or not self.guest_has_permission(
            "21"
        ):
            return
        fetched = self._standby_plans_fetched_at
        if fetched is not None and datetime.now(UTC) - fetched < _PLAN_FETCH_INTERVAL:
            return
        try:
            await self.async_get_standby_plans()
        except UpdateFailed as exc:
            _LOGGER.debug("Plan fetch failed: vin=%s, error=%s", self._vin[-6:], exc)

    @property
    def maintenance(self) -> MaintenanceHistory | None:
        """Last fetched service history, ``None`` before the first fetch."""
        return self._maintenance

    async def async_get_maintenance(self) -> MaintenanceHistory | None:
        """Fetch the service history and cache it.

        Returns ``None`` when the cloud doesn't offer maintenance for this car.
        Other failures raise ``UpdateFailed``.
        """

        async def _handler(client: BydClient) -> MaintenanceHistory | None:
            try:
                return await client.get_maintenance_history(self._vin)
            except BydEndpointNotSupportedError:
                return None

        result: MaintenanceHistory | None = await self._api.async_call(
            _handler, vin=self._vin, command="get_maintenance_history"
        )
        self._maintenance_fetched_at = datetime.now(UTC)
        self._maintenance_supported = result is not None
        if result is not None:
            self._maintenance = result
        return result

    async def async_maintenance_supported(self) -> bool:
        """Whether to add maintenance entities, probing the cloud once at setup."""
        async with self._maintenance_probe:
            if self._maintenance_supported is None:
                try:
                    await self.async_get_maintenance()
                except UpdateFailed as exc:
                    _LOGGER.debug("Maintenance fetch failed at setup: error=%s", exc)
                    return True
        return self._maintenance_supported is not False

    async def _async_refresh_maintenance(self) -> None:
        if self._maintenance_supported is False:
            return
        fetched = self._maintenance_fetched_at
        if (
            fetched is not None
            and datetime.now(UTC) - fetched < _MAINTENANCE_FETCH_INTERVAL
        ):
            return
        try:
            await self.async_get_maintenance()
        except UpdateFailed as exc:
            _LOGGER.debug(
                "Maintenance fetch failed: vin=%s, error=%s", self._vin[-6:], exc
            )

    @property
    def ota(self) -> OtaUpgradeInfo | None:
        """Last fetched firmware status, ``None`` before the first fetch."""
        return self._ota

    async def async_get_ota(self) -> OtaUpgradeInfo | None:
        """Fetch the firmware status and cache it.

        Returns ``None`` when the cloud doesn't offer OTA for this car.
        Other failures raise ``UpdateFailed``.
        """

        async def _handler(client: BydClient) -> OtaUpgradeInfo | None:
            try:
                return await client.get_ota_version(self._vin)
            except BydEndpointNotSupportedError:
                return None

        result: OtaUpgradeInfo | None = await self._api.async_call(
            _handler, vin=self._vin, command="get_ota_version"
        )
        self._ota_fetched_at = datetime.now(UTC)
        self._ota_supported = result is not None
        if result is not None:
            self._ota = result
        return result

    async def async_ota_supported(self) -> bool:
        """Whether to add OTA entities, probing the cloud once at setup.

        A failed probe counts as supported, so a flaky cloud at startup
        doesn't drop the entities; the telemetry poll retries.
        """
        vehicle = getattr(self, "_vehicle", None)
        if vehicle is not None and getattr(vehicle, "vehicle_fun_learn_info", None):
            if not getattr(vehicle, "ota_upgrade_supported", True):
                self._ota_supported = False
                return False
        if not self.capability_supported("mobile_ota"):
            self._ota_supported = False
            return False
        async with self._ota_probe:
            if self._ota_supported is None:
                try:
                    await self.async_get_ota()
                except UpdateFailed as exc:
                    _LOGGER.debug("OTA fetch failed at setup: error=%s", exc)
                    return True
        return self._ota_supported is not False

    async def _async_refresh_ota(self) -> None:
        # piggybacks on the telemetry poll like the plans
        if self._ota_supported is False:
            return
        fetched = self._ota_fetched_at
        if fetched is not None and datetime.now(UTC) - fetched < _OTA_FETCH_INTERVAL:
            return
        try:
            await self.async_get_ota()
        except UpdateFailed as exc:
            _LOGGER.debug("OTA fetch failed: vin=%s, error=%s", self._vin[-6:], exc)

    async def async_set_ota_auto_upgrade(
        self, *, enabled: bool | None = None, at: str | None = None
    ) -> None:
        """Change night auto-upgrade, keeping whichever setting isn't given."""

        def _merged() -> tuple[bool | None, str | None]:
            ota = self._ota
            new_enabled, new_at = enabled, at
            # the cloud leaves out what it doesn't know as an empty string
            if new_enabled is None and ota is not None and ota.auto_upgrade_switch:
                new_enabled = ota.auto_upgrade_enabled
            if new_at is None and ota is not None:
                new_at = ota.auto_upgrade_time or None
            return new_enabled, new_at

        try:
            new_enabled, new_at = _merged()
            if new_enabled is None or new_at is None:
                await self.async_get_ota()
                new_enabled, new_at = _merged()
            if new_enabled is None or new_at is None:
                ota = self._ota
                if ota is None or not (
                    ota.auto_upgrade_switch or ota.auto_upgrade_time
                ):
                    # setting either one needs the other, so neither can go first
                    missing = "settings"
                else:
                    missing = "time" if new_at is None else "switch"
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=f"ota_{missing}_unknown",
                )

            async def _handler(client: BydClient) -> None:
                await client.set_ota_auto_upgrade(
                    self._vin, enabled=new_enabled, auto_upgrade_time=new_at
                )

            await self._api.async_call(
                _handler, vin=self._vin, command="set_ota_auto_upgrade"
            )
            await self.async_get_ota()
        except UpdateFailed as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ota_write_failed",
                translation_placeholders={"error": str(exc)},
            ) from exc
        finally:
            self.async_update_listeners()

    async def _async_plan_write(
        self,
        command: str,
        call: Callable[[BydClient], Awaitable[StandbyPlanList]],
    ) -> StandbyPlanList:
        try:
            result: StandbyPlanList = await self._api.async_call(
                call, vin=self._vin, command=command
            )
        except BydStandbyScheduleError as exc:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="plan_time_too_soon"
            ) from exc
        except UpdateFailed as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="plan_write_failed",
                translation_placeholders={"error": str(exc)},
            ) from exc
        await async_warm_plan_zones(self.hass, result.plans)
        self._standby_plans = result
        self._standby_plans_fetched_at = datetime.now(UTC)
        self.async_update_listeners()
        return result

    async def async_save_standby_plan(
        self, plan: StandbyPlan, schedule: StandbySchedule | None = None
    ) -> StandbyPlanList:
        """Save a plan and return the fresh plans."""
        return await self._async_plan_write(
            "save_standby_plan",
            lambda client: client.save_standby_plan(self._vin, plan, schedule=schedule),
        )

    async def async_create_standby_plan(
        self,
        name: str,
        commands: list[StandbyPlanCommand],
        schedule: StandbySchedule,
    ) -> StandbyPlanList:
        """Create a plan and return the fresh plans."""

        async def _create(client: BydClient) -> StandbyPlanList:
            await client.create_standby_plan(
                self._vin, name, commands, schedule=schedule
            )
            return await client.get_standby_plans(self._vin)

        return await self._async_plan_write("create_standby_plan", _create)

    async def async_delete_standby_plan(self, plan_id: str) -> StandbyPlanList:
        """Delete a user plan and return the fresh plans."""
        return await self._async_plan_write(
            "delete_standby_plan",
            lambda client: client.delete_standby_plan(self._vin, plan_id),
        )

    async def async_set_default_standby_plan(self, plan_id: str) -> StandbyPlanList:
        """Make a plan the default and return the fresh plans."""
        return await self._async_plan_write(
            "set_default_standby_plan",
            lambda client: client.set_default_standby_plan(self._vin, plan_id),
        )

    async def async_run_standby_plan(self, plan_id: str) -> None:
        """Run a plan now."""
        try:
            await self._api.async_call(
                lambda client: client.run_standby_plan(self._vin, plan_id),
                vin=self._vin,
                command="run_standby_plan",
            )
        except UpdateFailed as exc:
            raise HomeAssistantError(f"Running climate plan failed: {exc}") from exc

    async def async_fetch_energy(self) -> None:
        """Service handler: fetch energy consumption and log the raw response.

        ``getEnergyConsumption`` is one of the endpoints BYD's cloud
        marks as ``code=1001`` on some VINs (pyBYD translates that to
        :class:`BydEndpointNotSupportedError`).  When that happens the
        ``energy_last_50km_*`` sensors will never populate from this
        endpoint, so we log the warning once and bail quietly on
        subsequent presses instead of spamming on every retry.
        """
        if self._car is None:
            return
        try:
            result = await self._car.update_energy()
        except BydEndpointNotSupportedError as exc:
            if not self._energy_endpoint_unsupported:
                _LOGGER.warning(
                    "Energy endpoint not supported for vin=%s — "
                    "energy_last_50km_* sensors will stay unavailable "
                    "(logged once only): %s",
                    self._vin,
                    exc,
                )
                self._energy_endpoint_unsupported = True
            return
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Service fetch_energy failed: vin=%s, error=%s",
                self._vin,
                exc,
            )
            return
        # Success: clear the unsupported flag in case the VIN's
        # capability changed (e.g. after a TBOX firmware update).
        self._energy_endpoint_unsupported = False
        _LOGGER.info(
            "fetch_energy result: vin=%s, payload=%s",
            self._vin[-6:],
            result,
        )

    async def async_request_schedule_update(
        self, property_name: str, new_value: Any
    ) -> None:
        """Queue a debounced update for the charging schedule.

        The cloud only takes a whole schedule, so this raises when the rest
        of it isn't known, also after reading it again.
        """
        updates = {property_name: new_value}
        if property_name == "end_time":
            # an end time only means something when not charging until full
            updates["charge_to_full"] = False
        await self._async_ensure_schedule({**self._pending_schedule_updates, **updates})
        self._pending_schedule_updates.update(updates)

        if self._debounce_timer is not None:
            self._debounce_timer()
            self._debounce_timer = None

        self.update_pending = True

        @callback
        def _execute_update(_now: Any) -> None:
            self._debounce_timer = None
            self.hass.async_create_task(self._async_execute_schedule_update())

        self._debounce_timer = async_call_later(
            self.hass,
            10.0,
            _execute_update,
        )

    def _read_schedule_charge(self) -> Any:
        """Charging schedule as read from the car, ``None`` when never read."""
        schedule = self.data.charging_schedule if self.data else None
        return schedule.charge if schedule else None

    async def _async_ensure_schedule(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Return the whole schedule with *updates*, reading it when needed."""
        merged = _merge_schedule(self._read_schedule_charge(), updates)
        if merged is not None:
            return merged
        if self._car is not None:
            try:
                await self._car.update_charging()
            except (BydApiError, BydTransportError) as exc:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="schedule_read_failed",
                    translation_placeholders={"error": str(exc)},
                ) from exc
            self.async_set_updated_data(self._car.state)
            merged = _merge_schedule(self._read_schedule_charge(), updates)
        if merged is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="schedule_unknown"
            )
        return merged

    async def _async_execute_schedule_update(self) -> None:
        """Execute the pending schedule update."""
        if not self._pending_schedule_updates:
            self.update_pending = False
            return

        updates = dict(self._pending_schedule_updates)
        self._pending_schedule_updates.clear()

        try:
            schedule = await self._async_ensure_schedule(updates)
            await self.async_save_charging_schedule(**schedule)
        except Exception as exc:
            _LOGGER.error("Debounced schedule save failed: %s", exc)
        finally:
            self.update_pending = False
            await self.async_request_refresh()

    async def async_save_charging_schedule(
        self,
        *,
        start_charge_time: str,
        end_charge_time: str,
        charge_way: str,
        enabled: bool = True,
    ) -> None:
        """Push a new smart-charging schedule and refresh the snapshot.

        Wire format follows the captured ``saveOrUpdate`` request:
        ``startChargeTime`` / ``endChargeTime`` are ``"HH:MM"`` strings
        (or the ``"full"`` sentinel on end), ``chargeWay`` selects the
        repeat (``"s"`` / ``"e"`` / comma-separated weekday indices),
        ``status`` is the enabled flag.
        """
        if self._car is None:
            raise HomeAssistantError(
                f"BYD vehicle {self._vin[-6:]} not ready for charging commands"
            )
        try:
            await self._car.save_charging_schedule(
                start_charge_time=start_charge_time,
                end_charge_time=end_charge_time,
                charge_way=charge_way,
                enabled=enabled,
            )
        except BydEndpointNotSupportedError as exc:
            raise HomeAssistantError(
                "save_charging_schedule not supported for this vehicle/region"
            ) from exc
        except BydDataUnavailableError as exc:
            # BYD code 6002: cloud accepted the request but couldn't
            # reach the vehicle (weak cellular signal, parked in a
            # garage, etc.).  Recoverable — surface a friendlier
            # message than the raw "endpoint failed: code=6002 …".
            raise HomeAssistantError(
                "Vehicle has a weak network signal — try again when "
                "it's back in coverage"
            ) from exc
        except BydRemoteControlError as exc:
            raise HomeAssistantError(
                f"save_charging_schedule failed to settle: {exc}"
            ) from exc
        except BydAuthenticationError as exc:
            raise HomeAssistantError(
                f"save_charging_schedule failed (auth): {exc}"
            ) from exc
        except (BydApiError, BydTransportError) as exc:
            raise HomeAssistantError(f"save_charging_schedule failed: {exc}") from exc

        _LOGGER.info(
            "save_charging_schedule accepted: vin=%s, "
            "start=%s end=%s charge_way=%s enabled=%s",
            self._vin[-6:],
            start_charge_time,
            end_charge_time,
            charge_way,
            enabled,
        )
        # ``car.save_charging_schedule`` polls ``changeResult`` until
        # the cloud reports a terminal state and then refreshes the
        # snapshot via ``update_charging`` — push the new snapshot out
        # to subscribers so dependent sensors update immediately.
        self.async_set_updated_data(self._car.state)

    async def async_start_charging(self) -> None:
        """Start charging immediately and refresh charging state on success.

        Raises :class:`HomeAssistantError` on failure (auth, transport,
        unsupported endpoint, polling timeout) so service callers see a
        loud failure rather than a silent no-op.
        """
        if self._car is None:
            raise HomeAssistantError(
                f"BYD vehicle {self._vin[-6:]} not ready for charging commands"
            )
        try:
            result = await self._car.start_charging()
        except BydEndpointNotSupportedError as exc:
            raise HomeAssistantError(
                "start_charging not supported for this vehicle/region"
            ) from exc
        except BydRemoteControlError as exc:
            raise HomeAssistantError(f"start_charging failed to settle: {exc}") from exc
        except BydAuthenticationError as exc:
            raise HomeAssistantError(f"start_charging failed (auth): {exc}") from exc
        except (BydApiError, BydTransportError) as exc:
            raise HomeAssistantError(f"start_charging failed: {exc}") from exc

        _LOGGER.info(
            "start_charging settled: vin=%s, message=%s",
            self._vin[-6:],
            result.message,
        )

        try:
            await self._car.update_charging()
            await self.async_request_refresh()
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "Post-start_charging refresh failed (non-fatal)",
                exc_info=True,
            )


class BydGpsUpdateCoordinator(_ReschedulingCoordinator):
    """Coordinator for GPS updates for a single VIN.

    Uses the ``BydCar`` from the telemetry coordinator so GPS data flows
    through the same state engine and benefits from the value-quality
    validators (Null Island rejection).
    """

    # See note on BydDataUpdateCoordinator above — same parent annotations.
    data: VehicleSnapshot | None
    update_interval: timedelta | None

    def __init__(
        self,
        hass: HomeAssistant,
        api: BydApi,
        vehicle: Vehicle,
        vin: str,
        poll_interval: int,
        *,
        telemetry_coordinator: BydDataUpdateCoordinator | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_gps_{vin[-6:]}",
            update_interval=timedelta(seconds=poll_interval),
        )
        self._api = api
        self._vehicle = vehicle
        self._vin = vin
        self._telemetry_coordinator = telemetry_coordinator
        self._fixed_interval = timedelta(seconds=poll_interval)
        self._polling_enabled = True
        self._force_next_refresh = False
        # True while GPS keeps failing with 8002, so the client is reset only
        # once per streak instead of on every poll.
        self._location_denied = False

    @property
    def polling_enabled(self) -> bool:
        return self._polling_enabled

    @property
    def poll_interval_seconds(self) -> int:
        """Return the configured GPS poll interval in seconds."""
        return int(self._fixed_interval.total_seconds())

    def set_poll_interval(self, seconds: int) -> None:
        """Set GPS poll interval in seconds."""
        self._fixed_interval = timedelta(seconds=seconds)
        if self._polling_enabled:
            self.update_interval = self._fixed_interval
            self._bring_pending_refresh_forward("GPS", self._vin)
        self.async_update_listeners()

    def set_polling_enabled(self, enabled: bool) -> bool:
        was_enabled = self._polling_enabled
        self._polling_enabled = bool(enabled)
        self.update_interval = self._fixed_interval if self._polling_enabled else None
        return not was_enabled and self._polling_enabled

    async def async_set_polling_enabled(self, enabled: bool) -> None:
        """Update polling state and resume scheduling when re-enabled."""
        if self.set_polling_enabled(enabled):
            await self.async_request_refresh()

    async def async_force_refresh(self) -> None:
        self._force_next_refresh = True
        await self.async_request_refresh()

    async def async_fetch_gps(self) -> None:
        """Service handler: fetch fresh GPS via BydCar."""
        car = self._get_car()
        if car is None:
            return
        try:
            result = await car.update_gps()
            _LOGGER.info(
                "fetch_gps result: vin=%s, payload=%s",
                self._vin[-6:],
                result,
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Service fetch_gps failed: vin=%s, error=%s",
                self._vin,
                exc,
            )

    def _get_car(self) -> BydCar | None:
        """Return BydCar from telemetry coordinator."""
        if self._telemetry_coordinator is not None:
            return self._telemetry_coordinator.car
        return None

    @callback
    def _async_handle_state_push(self, snapshot: VehicleSnapshot) -> None:
        """Update GPS state from a push and reset next poll on new GPS timestamp."""
        if snapshot.gps is None:
            return

        previous_timestamp = None
        if self.data is not None and self.data.gps is not None:
            previous_timestamp = getattr(self.data.gps, "gps_timestamp", None)

        current_timestamp = getattr(snapshot.gps, "gps_timestamp", None)

        if current_timestamp is not None and current_timestamp != previous_timestamp:
            self.async_set_updated_data(snapshot)
            return

        self.data = snapshot
        self.last_update_success = True
        self.async_update_listeners()

    async def _async_update_data(self) -> VehicleSnapshot:
        """Fetch GPS data and return the current car state snapshot."""
        _LOGGER.debug("GPS refresh started: vin=%s", self._vin[-6:])
        force = self._force_next_refresh
        self._force_next_refresh = False

        if not self._polling_enabled and not force:
            if self.data is not None:
                return self.data
            return VehicleSnapshot(vehicle=self._vehicle)

        if not _vehicle_has_guest_permission(getattr(self, "_vehicle", None), "31"):
            if self.data is not None:
                return self.data
            return VehicleSnapshot(vehicle=self._vehicle)

        car = self._get_car()
        if car is None:
            if self.data is not None:
                return self.data
            return VehicleSnapshot(vehicle=self._vehicle)

        try:
            await car.update_gps()
        except _AUTH_ERRORS as exc:
            raise _translate_auth_error(exc) from exc
        except BydDataUnavailableError:
            self._location_denied = False
            _LOGGER.debug(
                "GPS data unavailable (vehicle may lack signal): vin=%s",
                self._vin,
            )
        except _RECOVERABLE_ERRORS as exc:
            if str(getattr(exc, "code", "")) != _LOCATION_PERMISSION_CODE:
                _LOGGER.warning("GPS fetch failed: vin=%s, error=%s", self._vin, exc)
            elif not self._location_denied:
                self._location_denied = True
                _LOGGER.warning(
                    "GPS fetch denied by BYD (code 8002): vin=%s. Allow location "
                    "access under Privacy in the BYD app; GPS will recover on "
                    "its own once it is enabled",
                    self._vin,
                )
                await self._api._invalidate_client()
            else:
                _LOGGER.debug("GPS still denied by BYD (8002): vin=%s", self._vin)
        else:
            self._location_denied = False

        snapshot = car.state
        if snapshot.gps is None:
            if self.data is not None:
                _LOGGER.debug(
                    "GPS unavailable, preserving last known position: vin=%s",
                    self._vin,
                )
                return self.data
            return VehicleSnapshot(vehicle=self._vehicle)

        if self._api.debug_dumps_enabled and snapshot.gps is not None:
            dump: dict[str, Any] = {
                "vin": self._vin,
                "sections": {"gps": snapshot.gps.model_dump(mode="json")},
            }
            self.hass.async_create_task(self._api.async_write_debug_dump("gps", dump))
        _LOGGER.debug(
            "GPS refresh succeeded: vin=%s, gps=%s",
            self._vin[-6:],
            snapshot.gps is not None,
        )
        return snapshot


def get_vehicle_display(vehicle: Vehicle) -> str:
    return vehicle.model_name or vehicle.vin
