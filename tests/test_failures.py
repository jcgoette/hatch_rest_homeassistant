"""Tests for how connection problems are reported."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak_retry_connector import BleakConnectionError
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

from custom_components.hatch_rest.api import PyHatchBabyRestAsync
from custom_components.hatch_rest.const import DOMAIN, MANUFACTURER_ID
from custom_components.hatch_rest.coordinator import HatchBabyRestUpdateCoordinator
from custom_components.hatch_rest.light import HatchBabyRestLight

API = "custom_components.hatch_rest.api"
FLOW = "custom_components.hatch_rest.config_flow"
STATE = bytearray([0, 0, 0, 0, 0, 0x43, 1, 2, 3, 100, 0x53, 5, 50, 0x50, 0])


@pytest.fixture(autouse=True)
def no_sleep():
    """Skip the pause after each command."""
    with patch(f"{API}.asyncio.sleep", new_callable=AsyncMock):
        yield


@pytest.fixture
def client() -> AsyncMock:
    """Create a connected Bluetooth client."""
    client = AsyncMock()
    client.is_connected = True
    client.read_gatt_char.return_value = STATE
    return client


@pytest.fixture
def connect(client):
    """Patch connecting so that it returns the client."""
    with patch(
        f"{API}.establish_connection", new_callable=AsyncMock, return_value=client
    ) as mock:
        yield mock


@pytest.fixture
def api(mock_ble_device) -> PyHatchBabyRestAsync:
    """Create API instance."""
    return PyHatchBabyRestAsync(mock_ble_device)


async def test_command_raises_when_connection_fails(api, connect):
    """A command that never reached the device is an error."""
    connect.side_effect = BleakConnectionError("out of range")
    with pytest.raises(HomeAssistantError, match="Could not connect"):
        await api.turn_power_on()
    assert api._active_operations == 0


async def test_command_retries_a_failed_write_once(api, connect, client):
    """One dropped write is recovered without an error."""
    client.write_gatt_char.side_effect = [BleakConnectionError("dropped"), None]
    await api.turn_power_on()
    assert client.write_gatt_char.await_count == 2
    assert api.power is True


async def test_command_raises_and_disconnects_when_writes_fail(api, connect, client):
    """A failed command must not hold on to the connection slot."""
    client.write_gatt_char.side_effect = BleakConnectionError("dropped")
    with pytest.raises(HomeAssistantError, match="Failed to send command"):
        await api.turn_power_on()
    assert client.write_gatt_char.await_count == 2
    client.disconnect.assert_awaited_once()
    assert api._active_operations == 0


@pytest.mark.parametrize(
    "read", [BleakConnectionError("dropped"), [bytearray(15)], [bytearray(2)]]
)
async def test_refresh_raises_and_disconnects(api, connect, client, read):
    """A failed or garbled read is an error, and releases the connection."""
    client.read_gatt_char.side_effect = read
    with pytest.raises(HomeAssistantError, match="Failed to read state"):
        await api.refresh_data()
    client.disconnect.assert_awaited_once()
    assert api._active_operations == 0
    assert api.power is None


async def test_poll_keeps_last_state_when_device_is_unreachable(
    hass: HomeAssistant, api, connect
):
    """A missed poll keeps the last known state, as before."""
    coordinator = HatchBabyRestUpdateCoordinator(hass, "aabbccddeeff", api)
    await coordinator.async_refresh()
    before = coordinator.data
    connect.side_effect = BleakConnectionError("out of range")
    api._client = None
    await coordinator.async_refresh()
    assert coordinator.data == before
    assert before["power"] is True


async def test_partial_light_command_publishes_what_worked(mock_coordinator):
    """If power on works and the color fails, Home Assistant still shows it as on."""
    mock_coordinator.data["power"] = False
    device = mock_coordinator.hatch_rest_device
    device.power = False

    async def power_on():
        device.power = True

    device.turn_power_on.side_effect = power_on
    device.set_color.side_effect = HomeAssistantError("dropped")
    light = HatchBabyRestLight(mock_coordinator)
    with pytest.raises(HomeAssistantError):
        await light.async_turn_on(rgb_color=(1, 2, 3))
    assert mock_coordinator.data["power"] is True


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


async def test_user_step_skips_unreachable_device(hass: HomeAssistant):
    """One Hatch out of range must not stop another from being added."""
    infos = {a: _info(a) for a in ("AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02")}

    def refresh(address):
        if address.endswith("01"):
            raise HomeAssistantError("out of range")

    result = await _start_user_flow(hass, infos, refresh)
    assert result["type"] == FlowResultType.FORM
    validator = next(iter(result["data_schema"].schema.values()))
    assert list(validator.container) == ["AA:BB:CC:DD:EE:02"]
