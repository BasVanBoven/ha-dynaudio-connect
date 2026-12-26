"""Diagnostics for the Dynaudio Connect integration."""

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant

from . import DynaudioConfigEntry
from .connect import Zone


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: DynaudioConfigEntry
) -> dict[str, Any]:
    """Return the state and the recent messages."""
    client = entry.runtime_data
    return {
        "data": async_redact_data(dict(entry.data), {CONF_HOST}),
        "options": dict(entry.options),
        "available": client.available,
        "connected": client.connected,
        "zones": {
            zone.name.lower(): {
                "shown": asdict(client.state(zone)),
                "reported": asdict(client.reported_state(zone)),
            }
            for zone in Zone
        },
        "seconds_ago_direction_payload": client.frames,
    }
