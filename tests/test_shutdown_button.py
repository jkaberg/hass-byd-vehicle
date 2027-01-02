"""The shut down button goes through pyBYD's public, gated command."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from pybyd.car import BydCar
from pybyd.exceptions import BydRemoteControlError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.byd_vehicle import button  # noqa: E402


def _button(car: Any) -> tuple[button.BydButton, list[str]]:
    description = next(
        d for d in button.BUTTON_DESCRIPTIONS if d.key == "shutdown_vehicle"
    )
    assert description.capability_key == "one_click_shutdown"
    entity = object.__new__(button.BydButton)
    entity.entity_description = description
    entity.coordinator = cast(Any, SimpleNamespace(car=car, has_operation_pin=True))
    refreshes: list[str] = []
    cast(Any, entity)._schedule_post_action_refresh = refreshes.append
    return entity, refreshes


@pytest.mark.asyncio
async def test_press_shuts_the_car_down() -> None:
    car = AsyncMock(spec=BydCar)
    entity, refreshes = _button(car)
    await entity.async_press()
    car.shutdown.assert_awaited_once_with()
    assert refreshes == ["shutdown_vehicle"]


@pytest.mark.asyncio
async def test_rejected_shutdown_is_an_error() -> None:
    car = AsyncMock(spec=BydCar)
    car.shutdown.side_effect = BydRemoteControlError("no", code="2", endpoint="x")
    entity, refreshes = _button(car)
    with pytest.raises(HomeAssistantError, match="rejected"):
        await entity.async_press()
    assert refreshes == []
