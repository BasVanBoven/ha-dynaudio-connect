"""The Dynaudio Connect integration."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .connect import DynaudioClient, DynaudioError
from .const import DOMAIN, PLATFORMS

type DynaudioConfigEntry = ConfigEntry[DynaudioClient]


async def async_setup_entry(hass: HomeAssistant, entry: DynaudioConfigEntry) -> None:
    """Connect to the hub and set up its zones."""
    client = DynaudioClient(entry.data[CONF_HOST])
    try:
        await client.start()
    except DynaudioError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"host": client.host},
        ) from err
    # Runs on unload, and also if the rest of the setup fails.
    entry.async_on_unload(client.stop)

    async def stop(_: Event) -> None:
        await client.stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop))

    entry.runtime_data = client
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: DynaudioConfigEntry) -> None:
    """Remove the zones. The connection is closed right after this."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
