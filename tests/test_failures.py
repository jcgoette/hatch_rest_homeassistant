"""Tests for how connection problems are reported."""

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.hatch_rest.const import DOMAIN, MANUFACTURER_ID

FLOW = "custom_components.hatch_rest.config_flow"


async def _start_user_flow(hass, infos, refresh):
    """Start the user step with the given discovered devices."""

    def make_api(ble_device):
        mock = MagicMock()
        mock.name = "Hatch Rest"
        mock.refresh_data = AsyncMock(side_effect=lambda: refresh(ble_device))
        return mock

    with (
        patch(
            f"{FLOW}.async_discovered_service_info",
            side_effect=lambda _hass: iter(infos.values()),
        ),
        patch(
            f"{FLOW}.async_ble_device_from_address",
            side_effect=lambda _hass, address: address,
        ),
        patch(f"{FLOW}.PyHatchBabyRestAsync", side_effect=make_api),
    ):
        return await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )


def _info(address: str, manufacturer: int = MANUFACTURER_ID) -> MagicMock:
    info = MagicMock(manufacturer_data={manufacturer: b"\x00"})
    info.address = address
    return info


async def test_user_step_survives_new_advertisements(hass: HomeAssistant):
    """A device appearing while we connect must not crash the flow."""
    infos = {"AA:BB:CC:DD:EE:FF": _info("AA:BB:CC:DD:EE:FF")}

    def refresh(_address):
        infos["11:22:33:44:55:66"] = _info("11:22:33:44:55:66", 9999)

    result = await _start_user_flow(hass, infos, refresh)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"
