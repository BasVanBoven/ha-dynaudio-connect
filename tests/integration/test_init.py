"""Tests of setup, unload and diagnostics."""

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.dynaudio.connect import DynaudioError

from .conftest import HOST, FakeClient


async def test_unload_closes_the_connection(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, client: FakeClient
) -> None:
    assert loaded_entry.state is ConfigEntryState.LOADED
    assert client.running
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    assert loaded_entry.state is ConfigEntryState.NOT_LOADED
    assert not client.running


async def test_stop_closes_the_connection(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, client: FakeClient
) -> None:
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert not client.running


async def test_setup_is_retried(
    hass: HomeAssistant, entry: MockConfigEntry, client: FakeClient
) -> None:
    client.start_error = DynaudioError("busy")
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    loaded_entry: MockConfigEntry,
) -> None:
    data = await get_diagnostics_for_config_entry(hass, hass_client, loaded_entry)
    assert HOST not in str(data)
    assert data["seconds_ago_direction_payload"] == [[0.1, "sent", "80"]]
    assert data["zones"]["red"]["reported"] == {
        "power": True,
        "source": 5,
        "volume": 5,
        "muted": False,
    }
