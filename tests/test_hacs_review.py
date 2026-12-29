"""Findings from the HACS review: reauth, guessed writes, secrets, sessions."""

from __future__ import annotations

import datetime
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.selector import TextSelector, TextSelectorType
from homeassistant.helpers.update_coordinator import UpdateFailed
from pybyd import (
    BydApiError,
    BydAuthenticationError,
    BydSessionExpiredError,
    BydTransportError,
)
from pybyd.models.hvac import HvacStatus
from pybyd.models.ota import OtaUpgradeInfo
from pybyd.models.smart_charging import SmartChargeDto

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.byd_vehicle import config_flow, coordinator  # noqa: E402
from custom_components.byd_vehicle.climate import BydClimate  # noqa: E402
from custom_components.byd_vehicle.coordinator import (  # noqa: E402
    BydApi,
    BydDataUpdateCoordinator,
    BydGpsUpdateCoordinator,
)
from custom_components.byd_vehicle.switch import (  # noqa: E402
    BydClimateCompressorSwitch,
    BydRepeatDailySwitch,
)

WRONG_PASSWORD = BydAuthenticationError("Login failed: code=3002", code="3002")
SESSION_EXPIRED = BydSessionExpiredError("code=1002", code="1002")
BUSY = BydAuthenticationError("Login failed: code=1033", code="1033")


# --- 1. secrets are masked ---


def test_password_and_pin_are_masked() -> None:
    schema = config_flow.BydVehicleConfigFlow()._build_user_schema().schema
    selectors = {str(key): value for key, value in schema.items()}
    for field in ("password", "control_pin"):
        assert isinstance(selectors[field], TextSelector)
        assert selectors[field].config["type"] == TextSelectorType.PASSWORD


# --- 2. a rejected login starts reauth ---


def _telemetry(car: Any) -> Any:
    entity: Any = object.__new__(BydDataUpdateCoordinator)
    entity._vin = "VIN0000000000001"
    entity._hvac_reconcile_due = False
    entity._realtime_endpoint_unsupported = False
    entity._schedule_hvac_final_reconcile_if_needed = MagicMock()
    entity._should_fetch_hvac = lambda *_a, **_k: True
    entity._api = SimpleNamespace(async_refresh_inbox=AsyncMock())
    entity._car = car
    return entity


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (WRONG_PASSWORD, ConfigEntryAuthFailed),
        (SESSION_EXPIRED, ConfigEntryAuthFailed),
        # a busy cloud must keep polling instead of asking for a password
        (BUSY, UpdateFailed),
    ],
)
@pytest.mark.parametrize("call", ["update_realtime", "update_hvac", "update_charging"])
@pytest.mark.asyncio
async def test_telemetry_login_errors(
    call: str, error: Exception, expected: type[Exception]
) -> None:
    car = AsyncMock(state=SimpleNamespace(hvac=None))
    getattr(car, call).side_effect = error
    with pytest.raises(expected):
        await _telemetry(car)._async_refresh_car(
            car, force_hvac=True, skip_charging=False
        )


@pytest.mark.parametrize(
    ("error", "expected"), [(WRONG_PASSWORD, ConfigEntryAuthFailed), (BUSY, UpdateFailed)]
)
@pytest.mark.asyncio
async def test_gps_login_errors(error: Exception, expected: type[Exception]) -> None:
    gps: Any = object.__new__(BydGpsUpdateCoordinator)
    gps._vin = "VIN0000000000001"
    gps._vehicle = None
    gps._force_next_refresh = False
    gps._polling_enabled = True
    gps._get_car = lambda: SimpleNamespace(update_gps=AsyncMock(side_effect=error))
    with pytest.raises(expected):
        await gps._async_update_data()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (WRONG_PASSWORD, ConfigEntryAuthFailed),
        (BUSY, UpdateFailed),
        (BydTransportError("timeout"), UpdateFailed),
    ],
)
@pytest.mark.asyncio
async def test_get_car_login_errors(
    error: Exception, expected: type[Exception]
) -> None:
    api: Any = object.__new__(BydApi)
    client = SimpleNamespace(get_car=AsyncMock(side_effect=error))
    api._ensure_client = AsyncMock(return_value=client)
    with pytest.raises(expected):
        await api.async_get_car("VIN", SimpleNamespace())


# --- 3a. charging schedule ---

FULL = {"startChargeTime": "23:15", "endChargeTime": "full", "chargeWay": "s"}


def _schedule_coordinator(
    known: dict[str, Any] | None, after_read: dict[str, Any] | None = None
) -> Any:
    def _state(raw: dict[str, Any] | None) -> Any:
        charge = SmartChargeDto.model_validate(raw) if raw is not None else None
        return SimpleNamespace(charging_schedule=SimpleNamespace(charge=charge))

    entity: Any = object.__new__(BydDataUpdateCoordinator)
    entity.hass = MagicMock()
    entity._pending_schedule_updates = {}
    entity._debounce_timer = None
    entity.update_pending = False
    entity.data = _state(known)
    entity._car = SimpleNamespace(update_charging=AsyncMock(), state=_state(after_read))
    entity.async_set_updated_data = lambda data: setattr(entity, "data", data)
    entity.async_request_refresh = AsyncMock()
    entity.async_save_charging_schedule = AsyncMock()
    return entity


async def _change(entity: Any, *updates: tuple[str, Any]) -> Any:
    with patch.object(coordinator, "async_call_later"):
        for name, value in updates:
            await entity.async_request_schedule_update(name, value)
    await entity._async_execute_schedule_update()
    return entity.async_save_charging_schedule


@pytest.mark.asyncio
async def test_schedule_change_keeps_the_rest() -> None:
    entity = _schedule_coordinator({**FULL, "status": "0"})
    save = await _change(entity, ("pattern", "e"))
    save.assert_awaited_once_with(
        start_charge_time="23:15",
        end_charge_time="full",
        charge_way="e",
        enabled=False,
    )
    entity._car.update_charging.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_schedule_is_read_first() -> None:
    entity = _schedule_coordinator(None, {**FULL, "status": "0"})
    save = await _change(entity, ("pattern", "e"))
    entity._car.update_charging.assert_awaited_once()
    assert save.await_args.kwargs["enabled"] is False
    assert save.await_args.kwargs["start_charge_time"] == "23:15"


@pytest.mark.parametrize("missing", ["startChargeTime", "chargeWay", "status", None])
@pytest.mark.asyncio
async def test_incomplete_schedule_is_never_guessed(missing: str | None) -> None:
    raw = {k: v for k, v in {**FULL, "status": "1"}.items() if k != missing}
    entity = _schedule_coordinator(None, raw if missing else None)
    name, value = (
        ("enabled", True) if missing != "status" else ("charge_to_full", True)
    )
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_request_schedule_update(name, value)
    assert err.value.translation_key == "schedule_unknown"
    assert entity._pending_schedule_updates == {}
    assert entity.update_pending is False


@pytest.mark.asyncio
async def test_schedule_read_failure_is_reported() -> None:
    entity = _schedule_coordinator(None)
    entity._car.update_charging.side_effect = BydApiError("busy")
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_request_schedule_update("enabled", True)
    assert err.value.translation_key == "schedule_read_failed"


@pytest.mark.asyncio
async def test_leaving_charge_to_full_needs_an_end_time() -> None:
    raw = {**FULL, "status": "1"}
    entity = _schedule_coordinator(raw, raw)
    with pytest.raises(HomeAssistantError):
        await entity.async_request_schedule_update("charge_to_full", False)
    save = await _change(entity, ("end_time", datetime.time(5, 45)))
    assert save.await_args.kwargs["end_charge_time"] == "05:45"


@pytest.mark.asyncio
async def test_refused_change_is_not_shown() -> None:
    switch: Any = object.__new__(BydRepeatDailySwitch)
    switch._optimistic_state = None
    switch.async_write_ha_state = MagicMock()
    switch.coordinator = _schedule_coordinator(None)
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    assert switch.is_on is None


# --- 3b. night auto-upgrade ---


def _ota_coordinator(known: OtaUpgradeInfo | None, read: OtaUpgradeInfo) -> Any:
    entity: Any = object.__new__(BydDataUpdateCoordinator)
    entity._vin = "VIN"
    entity._ota = known
    entity.async_update_listeners = lambda: None
    entity.client = SimpleNamespace(set_ota_auto_upgrade=AsyncMock())

    async def _read() -> None:
        entity._ota = read

    async def _call(handler: Any, **_: Any) -> Any:
        return await handler(entity.client)

    entity.async_get_ota = AsyncMock(side_effect=_read)
    entity._api = SimpleNamespace(async_call=_call)
    return entity


@pytest.mark.asyncio
async def test_missing_upgrade_time_is_read_first() -> None:
    read = OtaUpgradeInfo(auto_upgrade_switch="0", auto_upgrade_time="4:30")
    entity = _ota_coordinator(None, read)
    await entity.async_set_ota_auto_upgrade(enabled=True)
    entity.client.set_ota_auto_upgrade.assert_awaited_once_with(
        "VIN", enabled=True, auto_upgrade_time="4:30"
    )


@pytest.mark.parametrize(
    ("reported", "change", "key"),
    [
        ({"auto_upgrade_switch": "0"}, {"enabled": True}, "ota_time_unknown"),
        ({"auto_upgrade_time": "4:30"}, {"at": "3:00"}, "ota_switch_unknown"),
        ({}, {"enabled": True}, "ota_settings_unknown"),
        ({}, {"at": "3:00"}, "ota_settings_unknown"),
    ],
)
@pytest.mark.asyncio
async def test_unknown_upgrade_setting_is_never_guessed(
    reported: dict[str, Any], change: dict[str, Any], key: str
) -> None:
    ota = OtaUpgradeInfo(**reported)
    entity = _ota_coordinator(ota, ota)
    with pytest.raises(HomeAssistantError) as err:
        await entity.async_set_ota_auto_upgrade(**change)
    assert err.value.translation_key == key
    entity.client.set_ota_auto_upgrade.assert_not_awaited()


# --- 3c. running climate ---


def _climate_entity(cls: Any, read: dict[str, Any]) -> Any:
    def _state(raw: dict[str, Any]) -> Any:
        return SimpleNamespace(hvac=HvacStatus.model_validate(raw), realtime=None)

    car = MagicMock(update_hvac=AsyncMock(), state=_state(read))
    car.hvac.temp_range = (15.0, 31.0)
    entity: Any = cls.__new__(cls)
    coord = SimpleNamespace(car=car, has_operation_pin=True, data=_state({"status": 1}))
    coord.async_set_updated_data = lambda data: setattr(coord, "data", data)
    entity.coordinator = coord
    entity._get_hvac_status = lambda: coord.data.hvac
    entity._get_ac_running = lambda: True
    entity._climate_duration = 10
    entity._execute_car_command = AsyncMock()
    entity.async_write_ha_state = MagicMock()
    return entity


async def _set(entity: Any) -> None:
    if isinstance(entity, BydClimate):
        await entity.async_set_fan_mode("5")
    else:
        await entity.async_turn_off()


@pytest.mark.parametrize("cls", [BydClimate, BydClimateCompressorSwitch])
@pytest.mark.asyncio
async def test_unknown_setpoint_is_read_first(cls: Any) -> None:
    entity = _climate_entity(cls, {"status": 1, "mainSettingTempNew": 25})
    await _set(entity)
    start = entity.coordinator.car.hvac.start
    assert start.call_args.kwargs["temperature"] == 25.0


@pytest.mark.parametrize("cls", [BydClimate, BydClimateCompressorSwitch])
@pytest.mark.asyncio
async def test_unknown_setpoint_is_never_guessed(cls: Any) -> None:
    entity = _climate_entity(cls, {"status": 1})
    with pytest.raises(HomeAssistantError) as err:
        await _set(entity)
    assert err.value.translation_key == "climate_setpoint_unknown"
    entity.coordinator.car.hvac.start.assert_not_called()


# --- smaller findings ---


@pytest.mark.asyncio
async def test_plan_write_warms_new_zones() -> None:
    entity: Any = object.__new__(BydDataUpdateCoordinator)
    entity._vin = "VIN"
    entity.hass = MagicMock()
    plans = SimpleNamespace(plans=["plan"])
    entity._api = SimpleNamespace(async_call=AsyncMock(return_value=plans))
    entity.async_update_listeners = MagicMock()
    with patch.object(coordinator, "async_warm_plan_zones", AsyncMock()) as warm:
        await entity._async_plan_write("save_standby_plan", MagicMock())
    warm.assert_awaited_once_with(entity.hass, ["plan"])


@pytest.mark.asyncio
async def test_config_flow_session_is_private_and_detached() -> None:
    hass: Any = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))
    data = {"username": "u", "password": "p", "country_code": "Austria"}
    session = MagicMock()
    with (
        patch.object(
            config_flow, "async_create_clientsession", return_value=session
        ) as create,
        patch.object(config_flow, "BydClient", side_effect=WRONG_PASSWORD),
        pytest.raises(BydAuthenticationError),
    ):
        await config_flow._validate_input(hass, data, {})
    assert create.call_args.kwargs["cookie_jar"] is not None
    session.detach.assert_called_once_with()
