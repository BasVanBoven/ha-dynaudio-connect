"""Tests of the config, reconfigure and options flows."""

from homeassistant.config_entries import SOURCE_SSDP, SOURCE_USER
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.ssdp import ATTR_UPNP_UDN, SsdpServiceInfo
from pytest_homeassistant.common import MockConfigEntry

from custom_components.dynaudio.connect import DynaudioError
from custom_components.dynaudio.const import CONF_MAX_VOLUME, CONF_ZONES, DOMAIN

from .conftest import HOST, MAC, FakeClient

UDN = "uuid:00000000-0000-0000-0000-001122334455"
SETTINGS = {CONF_ZONES: ["red"], CONF_MAX_VOLUME: 13}


def discovery(host: str = HOST, udn: str | None = UDN) -> SsdpServiceInfo:
    return SsdpServiceInfo(
        ssdp_usn="usn",
        ssdp_st="st",
        ssdp_location=f"http://{host}:49152/description.xml",
        upnp={ATTR_UPNP_UDN: udn} if udn else {},
    )


async def test_user_flow(hass: HomeAssistant, client: FakeClient) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    client.start_error = DynaudioError("busy")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    assert result["errors"] == {"base": "cannot_connect"}

    client.start_error = None
    client.mac = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    assert result["errors"] == {"base": "cannot_connect"}

    client.mac = MAC
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: f" {HOST} "}
    )
    assert result["step_id"] == "settings"
    assert not client.running

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], SETTINGS | {CONF_ZONES: []}
    )
    assert result["errors"] == {CONF_ZONES: "no_zones"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], SETTINGS | {CONF_ZONES: ["blue", "red"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Dynaudio"
    assert result["data"] == {CONF_HOST: HOST}
    assert result["options"] == {CONF_ZONES: ["red", "blue"], CONF_MAX_VOLUME: 13}
    assert result["result"].unique_id == MAC


async def test_user_flow_already_configured(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: HOST}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_discovery(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_SSDP}, data=discovery()
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], SETTINGS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == MAC


async def test_discovery_without_id(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_SSDP}, data=discovery(udn=None)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


async def test_known_hub_at_a_new_address(
    hass: HomeAssistant, loaded_entry: MockConfigEntry
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_SSDP}, data=discovery("192.0.2.11")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert loaded_entry.data[CONF_HOST] == "192.0.2.11"

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: "192.0.2.12"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert loaded_entry.data[CONF_HOST] == "192.0.2.12"
    await hass.async_block_till_done()


async def test_reconfigure_to_a_different_hub(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, client: FakeClient
) -> None:
    client.mac = "00:11:22:33:44:66"
    result = await loaded_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.0.2.11"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "different_hub"
    assert loaded_entry.data == {CONF_HOST: HOST}


async def test_reconfigure(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, client: FakeClient
) -> None:
    result = await loaded_entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"

    client.start_error = DynaudioError("busy")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.0.2.11"}
    )
    assert result["errors"] == {"base": "cannot_connect"}

    client.start_error = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.0.2.11"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert loaded_entry.data == {CONF_HOST: "192.0.2.11"}


async def test_options(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], SETTINGS | {CONF_ZONES: []}
    )
    assert result["errors"] == {CONF_ZONES: "no_zones"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], SETTINGS | {CONF_ZONES: ["green"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert loaded_entry.options == {CONF_ZONES: ["green"], CONF_MAX_VOLUME: 13}
    # Still the only zone, so it gets the short name.
    assert [state.name for state in hass.states.async_all("media_player")] == [
        "Dynaudio"
    ]
