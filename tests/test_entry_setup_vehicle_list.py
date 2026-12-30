"""The setup tries again when the vehicle list is an error answer.

WebApi returns the JSON body of an HTTP 4xx answer like data. Without a vehicle list it says
nothing about the account, so the setup must not end with the permanent "No cars found".
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientResponseError
import pytest

from custom_components import mbapi2020
from custom_components.mbapi2020.webapi import WebApi
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

from .conftest import SYNTH_VIN, FakeConfigEntry

CAR = {"vin": SYNTH_VIN}


def make_api(status: int, body: str) -> WebApi:
    """Return the API with a server that answers the vehicle list with this status and body."""

    def raise_for_status() -> None:
        if status >= 400:
            raise ClientResponseError(SimpleNamespace(real_url="https://server/v2/vehicles"), (), status=status)

    response = SimpleNamespace(
        status=status,
        text=AsyncMock(return_value=body),
        # aiohttp returns None for an empty body
        json=AsyncMock(return_value=json.loads(body) if body else None),
        raise_for_status=raise_for_status,
    )
    session = MagicMock(closed=False)
    session.request.return_value.__aenter__ = AsyncMock(return_value=response)
    session.request.return_value.__aexit__ = AsyncMock(return_value=False)
    oauth = SimpleNamespace(async_get_cached_token=AsyncMock(return_value={"access_token": "token"}))
    app_version = SimpleNamespace(async_refresh=AsyncMock(), apply_webapi_headers=lambda headers: None)
    api = WebApi(None, oauth, session, "Europe", app_version)
    api.session_id = "session"
    api.get_config = AsyncMock(return_value={})
    api.get_fleet_info = AsyncMock(return_value={})
    return api


def run_setup(monkeypatch: pytest.MonkeyPatch, status: int, body: str) -> SimpleNamespace:
    """Run the entry setup against this answer and return the coordinator."""
    api = make_api(status, body)
    client = SimpleNamespace(
        cars={},
        oauth=SimpleNamespace(async_get_cached_token=AsyncMock(return_value={"access_token": "token"})),
        set_rlock_mode=AsyncMock(),
        webapi=api,
        write_debug_json_output=None,
    )
    coordinator = SimpleNamespace(
        async_config_entry_first_refresh=AsyncMock(),
        async_forward_platforms=AsyncMock(),
        client=client,
        ws_connect=AsyncMock(),
    )

    async def setup_car(_hass: Any, _coordinator: Any, _entry: Any, car: dict, _config: dict) -> None:
        client.cars[car["vin"]] = car

    monkeypatch.setattr(mbapi2020, "MBAPI2020DataUpdateCoordinator", lambda hass, entry: coordinator)
    monkeypatch.setattr(mbapi2020, "_setup_car", setup_car)
    monkeypatch.setattr(mbapi2020, "registered_vins", lambda hass, entry: {})
    monkeypatch.setattr(mbapi2020, "async_get_unknown_data", lambda hass: SimpleNamespace(async_load=AsyncMock()))

    async def run() -> None:
        coordinator.dataload_complete = asyncio.Event()
        coordinator.dataload_complete.set()
        hass = SimpleNamespace(data={}, async_add_executor_job=MagicMock(), loop=asyncio.get_running_loop())
        entry = FakeConfigEntry()
        entry.entry_id = "entry"
        assert await mbapi2020.async_setup_entry(hass, entry)

    asyncio.run(run())
    return coordinator


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, '{"code": "401", "errors": ["Unauthorized"]}'),
        (403, '{"code": "403", "errors": ["Forbidden"]}'),
        (429, '{"code": "429", "errors": ["Too many requests"]}'),
        (429, '"Too many requests"'),
        (429, ""),
        (500, '{"code": "500", "errors": ["Internal error"]}'),
    ],
)
def test_error_answer_is_retried(monkeypatch: pytest.MonkeyPatch, status: int, body: str) -> None:
    """Home Assistant tries again on its own after ConfigEntryNotReady."""
    with pytest.raises(ConfigEntryNotReady):
        run_setup(monkeypatch, status, body)


@pytest.mark.parametrize("answer", [{"assignedVehicles": []}, {"assignedVehicles": [], "fleets": []}, {"fleets": []}])
def test_account_without_vehicles_is_permanent(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> None:
    """A valid answer without a car is not retried, the user has to look at the account."""
    with pytest.raises(ConfigEntryError, match="No cars found"):
        run_setup(monkeypatch, 200, json.dumps(answer))


@pytest.mark.parametrize(
    "answer",
    [
        {"assignedVehicles": [CAR]},
        {"assignedVehicles": [], "fleets": [{"bookedVehicles": [CAR]}]},
        {"fleets": [{"bookedVehicles": [CAR]}]},
    ],
)
def test_vehicle_list_continues_the_setup(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> None:
    """Assigned cars and cars booked in a fleet are set up, also without a list of assigned cars."""
    coordinator = run_setup(monkeypatch, 200, json.dumps(answer))

    assert set(coordinator.client.cars) == {SYNTH_VIN}
    coordinator.async_forward_platforms.assert_awaited_once()
