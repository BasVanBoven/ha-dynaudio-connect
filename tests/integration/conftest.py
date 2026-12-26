"""Fixtures for the Home Assistant tests."""

import asyncio
from collections.abc import Callable, Generator
from typing import Any
from unittest.mock import Mock, patch

from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.dynaudio.connect import (
    Attribute,
    DynaudioError,
    Outcome,
    Source,
    Zone,
    ZoneState,
)
from custom_components.dynaudio.const import CONF_MAX_VOLUME, CONF_ZONES, DOMAIN

HOST = "192.0.2.10"
MAC = "00:11:22:33:44:55"


class FakeClient:
    """Stands in for DynaudioClient. Requests succeed unless told otherwise."""

    def __init__(self) -> None:
        self.host = HOST
        self.mac: str | None = MAC
        self.available = True
        self.connected = True
        self.frames: list[tuple[float, str, str]] = [(0.1, "sent", "80")]
        self.states = {zone: ZoneState(True, Source.USB, 5, False) for zone in Zone}
        self.requests: list[tuple[Zone, Attribute, Any]] = []
        self.start_error: DynaudioError | None = None
        self.detected = {Zone.RED}
        # None leaves requests pending.
        self.outcome: Outcome | None = Outcome.CONFIRMED
        self.pending: list[asyncio.Future[Outcome]] = []
        self.running = False
        self._listeners: list[Callable[[], None]] = []

    async def start(self) -> None:
        if self.start_error:
            raise self.start_error
        self.running = True

    async def stop(self) -> None:
        self.running = False

    async def detect_zones(self, duration: float) -> set[Zone]:
        return self.detected

    def state(self, zone: Zone) -> ZoneState:
        return self.states[zone]

    reported_state = state

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def notify(self) -> None:
        for listener in self._listeners:
            listener()

    def request(
        self, zone: Zone, attribute: Attribute, value: Any
    ) -> asyncio.Future[Outcome]:
        if not self.available:
            raise DynaudioError
        self.requests.append((zone, attribute, value))
        state = {name: getattr(self.states[zone], name) for name in Attribute}
        self.states[zone] = ZoneState(**(state | {attribute.value: value}))
        future = asyncio.get_running_loop().create_future()
        if self.outcome:
            future.set_result(self.outcome)
        self.pending.append(future)
        return future


@pytest.fixture(autouse=True)
def ssdp_scanner() -> Generator[None]:
    """Do not listen for real devices."""
    with patch("homeassistant.components.ssdp.Scanner", autospec=True) as scanner:
        scanner.return_value.async_register_callback.return_value = Mock()
        yield


@pytest.fixture(autouse=True)
def client() -> Generator[FakeClient]:
    """Replace the client everywhere."""
    fake = FakeClient()
    with (
        patch("custom_components.dynaudio.DynaudioClient", return_value=fake),
        patch(
            "custom_components.dynaudio.config_flow.DynaudioClient", return_value=fake
        ),
    ):
        yield fake


@pytest.fixture
def zones() -> list[str]:
    """Return the configured zones. Override with parametrize."""
    return ["red"]


@pytest.fixture
def entry(hass: HomeAssistant, zones: list[str]) -> MockConfigEntry:
    """Return an entry that is not set up yet."""
    mock_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dynaudio",
        unique_id=MAC,
        data={CONF_HOST: HOST},
        options={CONF_ZONES: zones, CONF_MAX_VOLUME: 10},
    )
    mock_entry.add_to_hass(hass)
    return mock_entry


@pytest.fixture
async def loaded_entry(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    """Return an entry that is set up."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry
