"""Tests of the media player."""

import asyncio
from typing import Any

from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.dynaudio.connect import (
    Attribute,
    Outcome,
    Source,
    Zone,
    ZoneState,
)

from .conftest import FakeClient

ENTITY = "media_player.dynaudio"


async def call(hass: HomeAssistant, action: str, **data: Any) -> None:
    await hass.services.async_call(
        MEDIA_PLAYER, action, {"entity_id": ENTITY, **data}, blocking=True
    )


@pytest.mark.usefixtures("loaded_entry")
async def test_state(hass: HomeAssistant, client: FakeClient) -> None:
    state = hass.states.get(ENTITY)
    assert state
    assert state.state == STATE_ON
    assert state.attributes["volume_level"] == 0.5
    assert state.attributes["source"] == "USB"
    assert state.attributes["is_volume_muted"] is False

    for zone_state, expected in (
        (ZoneState(), STATE_UNKNOWN),
        (ZoneState(power=False), STATE_OFF),
    ):
        client.states[Zone.RED] = zone_state
        client.notify()
        assert hass.states.is_state(ENTITY, expected)

    client.available = False
    client.notify()
    assert hass.states.is_state(ENTITY, STATE_UNAVAILABLE)


@pytest.mark.usefixtures("loaded_entry")
async def test_volume_above_maximum(hass: HomeAssistant, client: FakeClient) -> None:
    client.states[Zone.RED] = ZoneState(True, Source.USB, 15, False)
    client.notify()
    state = hass.states.get(ENTITY)
    assert state
    assert state.attributes["volume_level"] == 1.0


@pytest.mark.parametrize("zones", [["red", "blue"]])
async def test_zones(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    assert set(hass.states.async_entity_ids(MEDIA_PLAYER)) == {
        "media_player.dynaudio_red_zone",
        "media_player.dynaudio_blue_zone",
    }
    hass.config_entries.async_update_entry(
        loaded_entry, options={**loaded_entry.options, "zones": ["blue"]}
    )
    await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.async_entity_ids(MEDIA_PLAYER) == [
        "media_player.dynaudio_blue_zone"
    ]


@pytest.mark.usefixtures("loaded_entry")
@pytest.mark.parametrize(
    ("action", "data", "attribute", "value"),
    [
        ("turn_on", {}, Attribute.POWER, True),
        ("turn_off", {}, Attribute.POWER, False),
        ("select_source", {"source": "Optical"}, Attribute.SOURCE, Source.OPTICAL),
        ("volume_set", {"volume_level": 0.7}, Attribute.VOLUME, 7),
        ("volume_up", {}, Attribute.VOLUME, 6),
        ("volume_down", {}, Attribute.VOLUME, 4),
        ("volume_mute", {"is_volume_muted": True}, Attribute.MUTED, True),
    ],
)
async def test_actions(
    hass: HomeAssistant,
    client: FakeClient,
    action: str,
    data: dict[str, Any],
    attribute: Attribute,
    value: Any,
) -> None:
    await call(hass, action, **data)
    assert client.requests == [(Zone.RED, attribute, value)]


@pytest.mark.usefixtures("loaded_entry")
async def test_rapid_volume_steps_add_up(
    hass: HomeAssistant, client: FakeClient
) -> None:
    client.outcome = None
    async with asyncio.timeout(1):
        for _ in range(3):
            await call(hass, "volume_up")
    assert [value for _, _, value in client.requests] == [6, 7, 8]


@pytest.mark.usefixtures("loaded_entry")
async def test_waits_for_confirmation(hass: HomeAssistant, client: FakeClient) -> None:
    client.outcome = None
    action = hass.async_create_task(call(hass, "select_source", source="Optical"))
    async with asyncio.timeout(1):
        while not client.pending:
            await asyncio.sleep(0)
    assert not action.done()

    client.pending[0].set_result(Outcome.CONFIRMED)
    await action


@pytest.mark.usefixtures("loaded_entry")
@pytest.mark.parametrize("outcome", [Outcome.UNCONFIRMED, Outcome.CONNECTION_LOST])
async def test_failure_is_reported(
    hass: HomeAssistant, client: FakeClient, outcome: Outcome
) -> None:
    client.outcome = outcome
    with pytest.raises(HomeAssistantError):
        await call(hass, "select_source", source="Optical")


@pytest.mark.usefixtures("loaded_entry")
async def test_replaced_request_is_not_a_failure(
    hass: HomeAssistant, client: FakeClient
) -> None:
    client.outcome = Outcome.REPLACED
    await call(hass, "select_source", source="Optical")


@pytest.mark.usefixtures("loaded_entry")
async def test_does_not_wait_while_off(hass: HomeAssistant, client: FakeClient) -> None:
    client.states[Zone.RED] = ZoneState(False, Source.USB, 5, False)
    client.notify()
    client.outcome = None
    async with asyncio.timeout(1):
        await call(hass, "select_source", source="Optical")
    assert client.requests == [(Zone.RED, Attribute.SOURCE, Source.OPTICAL)]


@pytest.mark.usefixtures("loaded_entry")
@pytest.mark.parametrize(
    ("action", "data", "message"),
    [
        ("turn_off", {}, "power to False"),
        ("volume_set", {"volume_level": 0.7}, "volume to 7"),
    ],
)
async def test_does_not_wait_but_logs_a_failure(
    hass: HomeAssistant,
    client: FakeClient,
    caplog: pytest.LogCaptureFixture,
    action: str,
    data: dict[str, Any],
    message: str,
) -> None:
    client.outcome = None
    async with asyncio.timeout(1):
        await call(hass, action, **data)
    client.pending[0].set_result(Outcome.UNCONFIRMED)
    await hass.async_block_till_done()
    assert f"{ENTITY} did not confirm the change of {message}" in caplog.text


@pytest.mark.usefixtures("loaded_entry")
async def test_unknown_source(hass: HomeAssistant, client: FakeClient) -> None:
    with pytest.raises(ServiceValidationError):
        await call(hass, "select_source", source="Gramophone")
    assert client.requests == []


@pytest.mark.usefixtures("loaded_entry")
async def test_connection_lost_just_before_the_action(
    hass: HomeAssistant, client: FakeClient
) -> None:
    # The entity has not been told yet.
    client.available = False
    with pytest.raises(HomeAssistantError):
        await call(hass, "turn_on")
