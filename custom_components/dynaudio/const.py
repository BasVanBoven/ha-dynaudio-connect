"""Constants for the Dynaudio Connect integration."""

from homeassistant.const import Platform

DOMAIN = "dynaudio"
PLATFORMS = [Platform.MEDIA_PLAYER]

# Also determines the default entity ID: media_player.dynaudio.
DEFAULT_TITLE = "Dynaudio"

CONF_ZONES = "zones"
CONF_MAX_VOLUME = "max_volume"

# The highest volume step of the hub.
HUB_MAX_VOLUME = 17
