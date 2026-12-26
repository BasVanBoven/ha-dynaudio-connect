"""Config flow for the Dynaudio Connect integration."""

from collections.abc import Iterable
from typing import Any, override
from urllib.parse import urlparse

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST
from homeassistant.core import callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)
from homeassistant.helpers.service_info.ssdp import ATTR_UPNP_UDN, SsdpServiceInfo
import probatio

from .connect import DynaudioClient, DynaudioError, Zone
from .const import (
    CONF_MAX_VOLUME,
    CONF_ZONES,
    DEFAULT_TITLE,
    DOMAIN,
    HUB_MAX_VOLUME,
)

# Speakers report about every 4 seconds.
DETECT_ZONES_DURATION = 6

HOST_SCHEMA = probatio.Schema({probatio.Required(CONF_HOST): TextSelector()})

SETTINGS_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_ZONES): SelectSelector(
            SelectSelectorConfig(
                options=[zone.name.lower() for zone in Zone],
                multiple=True,
                mode=SelectSelectorMode.LIST,
                translation_key="zone",
            )
        ),
        probatio.Required(CONF_MAX_VOLUME): NumberSelector(
            NumberSelectorConfig(
                min=1, max=HUB_MAX_VOLUME, step=1, mode=NumberSelectorMode.SLIDER
            )
        ),
    }
)


async def _detect_hub(host: str) -> tuple[str, set[Zone]]:
    """Return the MAC address of the hub and the zones with active speakers."""
    client = DynaudioClient(host)
    await client.start()
    try:
        zones = await client.detect_zones(DETECT_ZONES_DURATION)
    finally:
        await client.stop()
    if client.mac is None:
        raise DynaudioError("The hub did not send its address")
    return format_mac(client.mac), zones


def _settings(zones: Iterable[Zone], max_volume: float) -> dict[str, Any]:
    return {
        CONF_ZONES: [zone.name.lower() for zone in sorted(zones)],
        CONF_MAX_VOLUME: int(max_volume),
    }


class DynaudioConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a hub, found by discovery or entered by hand."""

    def __init__(self) -> None:
        """Start without a known hub."""
        self._host = ""
        self._detected: set[Zone] = set()

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return DynaudioOptionsFlow()

    @override
    async def async_step_ssdp(
        self, discovery_info: SsdpServiceInfo
    ) -> ConfigFlowResult:
        """Handle a discovered hub."""
        host = urlparse(discovery_info.ssdp_location or "").hostname
        udn = discovery_info.upnp.get(ATTR_UPNP_UDN)
        if not host or not udn:
            return self.async_abort(reason="cannot_connect")

        # The UDN of the hub ends with its MAC address.
        await self.async_set_unique_id(format_mac(udn.rpartition("-")[2]))
        self._abort_if_unique_id_configured(updates={CONF_HOST: host})

        self._host = host
        self.context["title_placeholders"] = {"name": f"{DEFAULT_TITLE} ({host})"}
        return await self.async_step_user()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the address and test it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            self._async_abort_entries_match({CONF_HOST: self._host})
            try:
                mac, self._detected = await _detect_hub(self._host)
            except DynaudioError:
                errors["base"] = "cannot_connect"
            else:
                # Continue even if the same hub was also discovered.
                await self.async_set_unique_id(mac, raise_on_progress=False)
                self._abort_if_unique_id_configured(updates={CONF_HOST: self._host})
                return await self.async_step_settings()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                HOST_SCHEMA, {CONF_HOST: self._host}
            ),
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the zones and the volume limit."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_ZONES]:
                return self.async_create_entry(
                    title=DEFAULT_TITLE,
                    data={CONF_HOST: self._host},
                    options=_parse_settings(user_input),
                )
            errors[CONF_ZONES] = "no_zones"
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                SETTINGS_SCHEMA,
                user_input or _settings(self._detected or {Zone.RED}, HUB_MAX_VOLUME),
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            self._async_abort_entries_match({CONF_HOST: host})
            try:
                # The hub accepts one connection. Do not compete with ourselves.
                if host != entry.data[CONF_HOST]:
                    mac, _ = await _detect_hub(host)
                    await self.async_set_unique_id(mac)
                    self._abort_if_unique_id_mismatch(reason="different_hub")
            except DynaudioError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_HOST: host}
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                HOST_SCHEMA, user_input or entry.data
            ),
            errors=errors,
        )


class DynaudioOptionsFlow(OptionsFlowWithReload):
    """Change the zones and the volume limit."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the settings."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_ZONES]:
                return self.async_create_entry(data=_parse_settings(user_input))
            errors[CONF_ZONES] = "no_zones"
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                SETTINGS_SCHEMA, user_input or self.config_entry.options
            ),
            errors=errors,
        )


def _parse_settings(user_input: dict[str, Any]) -> dict[str, Any]:
    zones = [Zone[name.upper()] for name in user_input[CONF_ZONES]]
    return _settings(zones, user_input[CONF_MAX_VOLUME])
