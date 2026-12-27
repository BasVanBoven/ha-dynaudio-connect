"""Media player for each zone of a Dynaudio Connect."""

import asyncio
import logging
from typing import Any, override

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DynaudioConfigEntry
from .connect import Attribute, DynaudioError, Outcome, Source, Zone
from .const import CONF_MAX_VOLUME, CONF_ZONES, DOMAIN

_LOGGER = logging.getLogger(__name__)

# The client takes care of sending commands one by one.
PARALLEL_UPDATES = 0

SOURCES = {
    "Minijack": Source.MINIJACK,
    "Line": Source.LINE,
    "Optical": Source.OPTICAL,
    "Coax": Source.COAX,
    "USB": Source.USB,
    "Bluetooth": Source.BLUETOOTH,
    "Stream": Source.STREAM,
}
SOURCE_NAMES = {source: name for name, source in SOURCES.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DynaudioConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add an entity for each selected zone, and remove those no longer selected."""
    entities = [DynaudioZone(entry, Zone[z.upper()]) for z in entry.options[CONF_ZONES]]

    registry = er.async_get(hass)
    unique_ids = {entity.unique_id for entity in entities}
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.unique_id not in unique_ids:
            registry.async_remove(registered.entity_id)

    async_add_entities(entities)


class DynaudioZone(MediaPlayerEntity):
    """A zone of the hub."""

    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_supported_features = (
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.TURN_OFF
        | MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
        | MediaPlayerEntityFeature.VOLUME_MUTE
    )

    def __init__(self, entry: DynaudioConfigEntry, zone: Zone) -> None:
        """Create the entity."""
        self._client = entry.runtime_data
        self._zone = zone
        self._max_volume: int = entry.options[CONF_MAX_VOLUME]
        zone_name = zone.name.lower()
        self._attr_unique_id = f"{entry.unique_id}_{zone_name}"
        self._attr_source_list = list(SOURCES)
        self._attr_volume_step = 1 / self._max_volume
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(entry.unique_id))},
            connections={(CONNECTION_NETWORK_MAC, str(entry.unique_id))},
            manufacturer="Dynaudio",
            model="Connect",
            name=entry.title,
        )
        if len(entry.options[CONF_ZONES]) == 1:
            # The only zone is simply named after the device.
            self._attr_name = None
        else:
            self._attr_translation_key = zone_name
        self._update_attributes()

    @override
    async def async_added_to_hass(self) -> None:
        """Follow changes from now on."""
        self.async_on_remove(self._client.subscribe(self._handle_change))
        self._update_attributes()

    @callback
    def _handle_change(self) -> None:
        self._update_attributes()
        self.async_write_ha_state()

    @callback
    def _update_attributes(self) -> None:
        state = self._client.state(self._zone)
        self._attr_available = self._client.available
        self._attr_state = {
            None: None,
            True: MediaPlayerState.ON,
            False: MediaPlayerState.OFF,
        }[state.power]
        self._attr_source = SOURCE_NAMES.get(state.source) if state.source else None
        self._attr_is_volume_muted = state.muted
        self._attr_volume_level = (
            None if state.volume is None else min(state.volume / self._max_volume, 1.0)
        )

    def _request(self, attribute: Attribute, value: Any) -> asyncio.Future[Outcome]:
        """Send a command without waiting for the result."""
        try:
            result = self._client.request(self._zone, attribute, value)
        except DynaudioError as err:
            raise self._connection_error() from err
        # Show the requested value right away, so that a second 'volume up' does
        # not start from the old volume.
        self._handle_change()
        return result

    async def _request_and_wait(self, attribute: Attribute, value: Any) -> None:
        """Send a command and wait until the speakers confirm it."""
        is_off = self.state == MediaPlayerState.OFF and attribute != Attribute.POWER
        result = self._request(attribute, value)
        if is_off:
            # It is only sent if the zone is switched on soon.
            return
        match await result:
            case Outcome.UNCONFIRMED:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="not_confirmed"
                )
            case Outcome.CONNECTION_LOST:
                raise self._connection_error()

    def _request_and_log(self, attribute: Attribute, value: Any) -> None:
        """Send a command, and only log it if the speakers do not confirm it."""
        is_off = self.state == MediaPlayerState.OFF

        def finished(result: asyncio.Future[Outcome]) -> None:
            if result.result() is Outcome.UNCONFIRMED and not is_off:
                _LOGGER.warning(
                    "%s did not confirm the change of %s to %s",
                    self.entity_id,
                    attribute,
                    value,
                )

        self._request(attribute, value).add_done_callback(finished)

    def _connection_error(self) -> HomeAssistantError:
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"host": self._client.host},
        )

    @override
    async def async_turn_on(self) -> None:
        """Turn the zone on."""
        await self._request_and_wait(Attribute.POWER, True)

    @override
    async def async_turn_off(self) -> None:
        """Turn the zone off.

        Does not wait: the only confirmation is that the speakers stay silent.
        """
        self._request_and_log(Attribute.POWER, False)

    @override
    async def async_select_source(self, source: str) -> None:
        """Select an input. Home Assistant does not check the name."""
        if source not in SOURCES:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_source",
                translation_placeholders={"source": source},
            )
        await self._request_and_wait(Attribute.SOURCE, SOURCES[source])

    @override
    async def async_set_volume_level(self, volume: float) -> None:
        """Set the volume, from 0 to 1. Also used by volume up and down.

        Does not wait: the speakers take more than 4 seconds to report it.
        """
        self._request_and_log(Attribute.VOLUME, round(volume * self._max_volume))

    @override
    async def async_mute_volume(self, mute: bool) -> None:
        """Mute or unmute."""
        await self._request_and_wait(Attribute.MUTED, mute)
