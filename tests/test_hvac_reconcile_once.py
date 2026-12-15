"""ON->OFF HVAC reconcile runs once, and command refreshes skip unrelated reads.

pyBYD applies an MQTT reply through the state engine (push path) and again
through the caller's return value (poll path). Both paths reach
``_schedule_hvac_final_reconcile_if_needed``; the transition must be acted on
once, and mid-refresh it must ride on that refresh's own HVAC fetch.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.byd_vehicle import (
    coordinator as coordinator_module,  # noqa: E402
)
from custom_components.byd_vehicle import entity as entity_module  # noqa: E402
from custom_components.byd_vehicle.coordinator import (  # noqa: E402
    BydDataUpdateCoordinator,
)
from custom_components.byd_vehicle.entity import BydVehicleEntity  # noqa: E402


def _snapshot(*, on: bool, ac_on: bool = False) -> Any:
    return SimpleNamespace(
        realtime=SimpleNamespace(is_vehicle_on=on, is_ac_running=False, timestamp=None),
        hvac=SimpleNamespace(is_ac_on=ac_on),
    )


async def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


class FakeCar:
    """A car whose update_realtime moves state and may fire a push."""

    def __init__(self, coordinator: Any, state: Any) -> None:
        self._coordinator = coordinator
        self.state = state
        self.next_state = state
        self.push_on_realtime = False
        self.push_on_charging = False
        self.hvac_calls = 0
        self.charging_calls = 0

    async def update_realtime(self) -> None:
        self.state = self.next_state
        if self.push_on_realtime:
            # what pyBYD's on_state_changed does for the MQTT reply
            self._coordinator._schedule_hvac_final_reconcile_if_needed(self.state)

    async def update_hvac(self) -> None:
        self.hvac_calls += 1

    async def update_charging(self) -> None:
        self.charging_calls += 1
        if self.push_on_charging:
            self._coordinator._schedule_hvac_final_reconcile_if_needed(self.state)


@pytest.fixture
def later(monkeypatch: pytest.MonkeyPatch) -> Mock:
    call_later = Mock(return_value=Mock())
    monkeypatch.setattr(coordinator_module, "async_call_later", call_later)
    return call_later


def _coordinator(*, was_on: bool, now_on: bool, ac_on: bool = False) -> Any:
    coordinator: Any = object.__new__(BydDataUpdateCoordinator)
    coordinator._vin = "TESTVIN0000000001"
    coordinator.update_pending = False
    coordinator._polling_enabled = True
    coordinator._force_next_refresh = False
    coordinator._force_hvac = True
    coordinator._force_charging = True
    coordinator._charging_fetched_at = None
    coordinator._fixed_interval = timedelta(seconds=300)
    coordinator._refresh_active = False
    coordinator._hvac_reconcile_due = False
    coordinator._last_vehicle_on = was_on
    coordinator._cancel_hvac_final_retry = None
    coordinator._realtime_endpoint_unsupported = False
    coordinator._api = SimpleNamespace(
        async_refresh_inbox=_noop, debug_dumps_enabled=False
    )
    coordinator._async_refresh_standby_plans = _noop
    coordinator._async_refresh_ota = _noop
    coordinator._async_refresh_maintenance = _noop
    coordinator._apply_charge_cadence = lambda *_a: None
    coordinator.data = _snapshot(on=was_on, ac_on=ac_on)
    tasks: list[Any] = []

    def create_task(coro: Any) -> None:
        tasks.append(coro.cr_frame.f_locals.get("attempt"))
        coro.close()

    coordinator.hass = SimpleNamespace(async_create_task=create_task)
    coordinator.tasks = tasks
    car = FakeCar(coordinator, coordinator.data)
    car.next_state = _snapshot(on=now_on, ac_on=ac_on)
    coordinator._car = car
    return coordinator


def test_push_during_refresh_fetches_hvac_once(later: Mock) -> None:
    coordinator = _coordinator(was_on=True, now_on=False)
    coordinator._car.push_on_realtime = True

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.hvac_calls == 1
    assert coordinator.tasks == []
    later.assert_called_once()


def test_http_fallback_without_push_still_reconciles(later: Mock) -> None:
    coordinator = _coordinator(was_on=True, now_on=False)

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.hvac_calls == 1
    assert coordinator.tasks == []
    later.assert_called_once()


def test_push_after_hvac_step_runs_reconcile_after_refresh(later: Mock) -> None:
    coordinator = _coordinator(was_on=True, now_on=True)
    car = coordinator._car

    async def turn_off_during_charging() -> None:
        car.charging_calls += 1
        car.state = _snapshot(on=False)
        coordinator._schedule_hvac_final_reconcile_if_needed(car.state)

    car.update_charging = turn_off_during_charging

    asyncio.run(coordinator._async_update_data())

    # car was on, so the HVAC step fetched before the change came in
    assert car.hvac_calls == 1
    assert coordinator.tasks == [1]
    assert coordinator._hvac_reconcile_due is False


def test_push_outside_refresh_reconciles_immediately(later: Mock) -> None:
    coordinator = _coordinator(was_on=True, now_on=False)

    coordinator._schedule_hvac_final_reconcile_if_needed(_snapshot(on=False))

    assert coordinator.tasks == [1]
    later.assert_called_once()


def test_transition_is_acted_on_once(later: Mock) -> None:
    coordinator = _coordinator(was_on=True, now_on=False)

    coordinator._schedule_hvac_final_reconcile_if_needed(_snapshot(on=False))
    coordinator._schedule_hvac_final_reconcile_if_needed(_snapshot(on=False))

    assert coordinator.tasks == [1]
    later.assert_called_once()


def test_off_to_off_refresh_does_nothing(later: Mock) -> None:
    coordinator = _coordinator(was_on=False, now_on=False)
    coordinator._car.push_on_realtime = True

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.hvac_calls == 0
    assert coordinator.tasks == []
    later.assert_not_called()


def test_vehicle_staying_on_cancels_pending_retry(later: Mock) -> None:
    """Unchanged from before: ON->ON cancels a retry left from an earlier OFF."""
    coordinator = _coordinator(was_on=True, now_on=False)
    coordinator._schedule_hvac_final_reconcile_if_needed(_snapshot(on=False))
    cancel = coordinator._cancel_hvac_final_retry
    coordinator._schedule_hvac_final_reconcile_if_needed(_snapshot(on=True))
    cancel.assert_not_called()

    coordinator._schedule_hvac_final_reconcile_if_needed(_snapshot(on=True))

    cancel.assert_called_once()
    assert coordinator._cancel_hvac_final_retry is None


def test_unknown_realtime_counts_as_off(later: Mock) -> None:
    """Same as before: a snapshot without realtime ends an ON state."""
    coordinator = _coordinator(was_on=True, now_on=False)

    coordinator._schedule_hvac_final_reconcile_if_needed(
        SimpleNamespace(realtime=None, hvac=None)
    )

    assert coordinator.tasks == [1]


# --- refresh scope after a command ------------------------------------


def _forced(coordinator: Any, **scope: bool) -> None:
    coordinator.async_request_refresh = AsyncMock()
    asyncio.run(coordinator.async_force_refresh(**scope))
    coordinator.async_request_refresh.assert_awaited_once()


def test_narrowed_force_refresh_skips_hvac_and_charging(
    later: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = _coordinator(was_on=False, now_on=False)
    monkeypatch.setattr(coordinator_module, "monotonic", lambda: 1000.0)
    coordinator._charging_fetched_at = 1000.0 - 299
    _forced(coordinator, hvac=False, charging=False)

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.hvac_calls == 0
    assert coordinator._car.charging_calls == 0


def test_narrowed_refresh_reads_charging_when_stale(
    later: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commands restart the poll timer; homePage must not starve."""
    coordinator = _coordinator(was_on=False, now_on=False)
    monkeypatch.setattr(coordinator_module, "monotonic", lambda: 1000.0)
    coordinator._charging_fetched_at = 1000.0 - 300
    _forced(coordinator, hvac=False, charging=False)

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.hvac_calls == 0
    assert coordinator._car.charging_calls == 1
    assert coordinator._charging_fetched_at == 1000.0


def test_narrowed_refresh_reads_charging_when_never_read(later: Mock) -> None:
    coordinator = _coordinator(was_on=False, now_on=False)
    _forced(coordinator, hvac=False, charging=False)

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.charging_calls == 1


def test_failed_charging_read_keeps_old_timestamp(later: Mock) -> None:
    coordinator = _coordinator(was_on=False, now_on=False)
    coordinator._charging_fetched_at = 5.0

    async def fail() -> None:
        raise coordinator_module.BydApiError("boom", code="1", endpoint="x")

    coordinator._car.update_charging = fail

    asyncio.run(coordinator._async_update_data())

    assert coordinator._charging_fetched_at == 5.0


def test_narrowed_scope_resets_for_next_refresh(
    later: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = _coordinator(was_on=False, now_on=False)
    monkeypatch.setattr(coordinator_module, "monotonic", lambda: 1000.0)
    coordinator._charging_fetched_at = 999.0
    _forced(coordinator, hvac=False, charging=False)
    asyncio.run(coordinator._async_update_data())

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.charging_calls == 1
    assert coordinator._force_hvac is True
    assert coordinator._force_charging is True


def test_default_force_refresh_reads_everything(later: Mock) -> None:
    coordinator = _coordinator(was_on=False, now_on=False)
    _forced(coordinator)

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.hvac_calls == 1
    assert coordinator._car.charging_calls == 1


def test_narrowed_scope_still_reads_hvac_while_car_on(later: Mock) -> None:
    coordinator = _coordinator(was_on=True, now_on=True)
    _forced(coordinator, hvac=False, charging=False)

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.hvac_calls == 1


def test_scope_on_unforced_refresh_is_ignored(later: Mock) -> None:
    coordinator = _coordinator(was_on=False, now_on=False)
    coordinator._force_hvac = False
    coordinator._force_charging = False

    asyncio.run(coordinator._async_update_data())

    assert coordinator._car.charging_calls == 1


@pytest.mark.parametrize(
    ("command", "hvac", "charging"),
    [
        ("lock", False, False),
        ("open_windows", False, False),
        ("flash_lights", False, False),
        ("car_on", True, False),
        ("start_climate", True, False),
        ("seat_climate_driver_seat_heating", True, False),
        ("battery_heat_on", True, True),
        ("some_future_command", True, False),
    ],
)
def test_post_action_refresh_scope(
    monkeypatch: pytest.MonkeyPatch, command: str, hvac: bool, charging: bool
) -> None:
    scheduled: list[Any] = []
    monkeypatch.setattr(
        entity_module,
        "async_call_later",
        lambda _hass, _delay, action: scheduled.append(action),
    )
    entity: Any = object.__new__(BydVehicleEntity)
    entity.hass = None
    entity.coordinator = SimpleNamespace(async_force_refresh=AsyncMock())

    entity._schedule_post_action_refresh(command)
    asyncio.run(scheduled[0](None))

    entity.coordinator.async_force_refresh.assert_awaited_once_with(
        hvac=hvac, charging=charging
    )
