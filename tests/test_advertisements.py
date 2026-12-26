"""Tests for reading the state that the device broadcasts."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothChange
from homeassistant.core import HomeAssistant

from custom_components.hatch_rest.api import PyHatchBabyRestAsync
from custom_components.hatch_rest.const import MANUFACTURER_ID, PyHatchBabyRestSound
from custom_components.hatch_rest.coordinator import HatchBabyRestUpdateCoordinator
from custom_components.hatch_rest.switch import HatchBabyRestSwitch

ADDRESS = "AA:BB:CC:DD:EE:FF"

# Captured from a 1st gen Rest that was turned on without Home Assistant. LIVE and CACHED
# came from two proxies at the same moment; CACHED was received 79 seconds earlier.
LIVE = bytes.fromhex("52546b2d8c6e43eb8e4816530d1d450000000000500165" + "80")
CACHED = bytes.fromhex("52546b2d8c1f43eb8e4816530d1d450000000000500165" + "80")
# CHAR_FEEDBACK read at that time: still the state after the last command, 10 hours before
FEEDBACK = bytes.fromhex("546b2cf94343c779d730530e2c50c26500000000")
LIVE_TIME = 0x6B2D8C6E


def adv(time=LIVE_TIME, power=0x01, sound=13, brightness=22) -> bytes:
    """Build an advertisement like LIVE."""
    data = bytearray(LIVE)
    data[2:6] = time.to_bytes(4, "big")
    data[10], data[12], data[21] = brightness, sound, power
    return bytes(data)


def service_info(data: bytes, source: str = "proxy") -> MagicMock:
    """Build Bluetooth service info."""
    return MagicMock(manufacturer_data={MANUFACTURER_ID: data}, source=source)


@pytest.fixture
def api(mock_ble_device) -> PyHatchBabyRestAsync:
    """Create an API instance whose device answers with FEEDBACK."""
    api = PyHatchBabyRestAsync(mock_ble_device)
    api._client = AsyncMock(is_connected=True)
    api._client.read_gatt_char.return_value = bytearray(FEEDBACK)
    return api


@pytest.fixture
def coordinator(hass: HomeAssistant, api) -> HatchBabyRestUpdateCoordinator:
    """Create a coordinator."""
    return HatchBabyRestUpdateCoordinator(hass, "aabbccddeeff", api)


def test_captured_advertisement(api):
    """The state is decoded from a real advertisement."""
    assert api.update_from_advertisement(LIVE, "a")
    assert api.power is True
    assert api.color == (235, 142, 72)
    assert api.brightness == 22
    assert api.sound == PyHatchBabyRestSound.twinkle
    assert api.volume == 29


@pytest.mark.parametrize(
    "data", [b"", LIVE[:21], b"X" * 24, LIVE[1:], LIVE.replace(b"P", b"Q")]
)
def test_unknown_advertisement_is_ignored(api, data):
    """Anything with another layout leaves the state alone."""
    assert not api.update_from_advertisement(data, "a")
    assert api.power is None


@pytest.mark.parametrize(
    ("power", "is_on"),
    [(0x01, True), (0x02, True), (0x1F, True), (0xC2, False), (0xDF, False)],
)
def test_power_values(api, power, is_on):
    """Power bytes seen in broadcasts while the device was known to be on or off."""
    assert api.update_from_advertisement(adv(power=power), "a")
    assert api.power is is_on


def test_unknown_sound(api):
    """A sound that isn't in the list doesn't block the rest of the state."""
    assert api.update_from_advertisement(adv(sound=200), "a")
    assert api.sound is None
    assert api.power is True


def test_old_copy_from_another_proxy_is_ignored(api):
    """A proxy repeating older data must not undo a change."""
    off = adv(power=0xC2)
    assert api.update_from_advertisement(off, "a")
    for _ in range(3):
        assert not api.update_from_advertisement(CACHED, "b")
    assert api.power is False


def test_device_clock_reset(api):
    """After a power cut the clock can restart, so older times must work again."""
    api.update_from_advertisement(LIVE, "a")
    assert not api.update_from_advertisement(adv(time=100, power=0xC2), "a")
    assert api.update_from_advertisement(adv(time=101, power=0xC2), "a")
    assert api.power is False
    assert api.update_from_advertisement(adv(time=102), "a")
    assert api.power is True


async def test_out_of_date_read_does_not_replace_live_state(api):
    """The bug: the device was on, but reading it said it was off."""
    api.update_from_advertisement(LIVE, "a")
    await api.refresh_data()
    assert api.power is True
    assert api.color == (235, 142, 72)
    assert api._active_operations == 0
    api._client.disconnect.assert_awaited_once()


async def test_read_after_a_command_is_used(api):
    """A read that is newer than the last advertisement is applied."""
    api.update_from_advertisement(LIVE, "a")
    newer = bytearray(FEEDBACK)
    newer[1:5] = (LIVE_TIME + 2).to_bytes(4, "big")
    api._client.read_gatt_char.return_value = newer
    with patch(
        "custom_components.hatch_rest.api.asyncio.sleep", new_callable=AsyncMock
    ):
        await api.turn_power_off()
    assert api.power is False
    # An advertisement from before the command arrives late
    assert not api.update_from_advertisement(LIVE, "a")
    assert api.power is False


async def test_change_on_the_device_reaches_home_assistant(coordinator):
    """Entities follow the broadcasts, and are only updated on changes."""
    await coordinator.async_refresh()
    switch = HatchBabyRestSwitch(coordinator)
    assert switch.is_on is False
    listener = MagicMock()
    unsubscribe = coordinator.async_add_listener(listener)

    for second in range(5):
        coordinator.async_handle_advertisement(
            service_info(adv(time=LIVE_TIME + second)), BluetoothChange.ADVERTISEMENT
        )
    assert switch.is_on is True
    listener.assert_called_once()

    # The switch did nothing here before, because it thought the device was off
    with patch.object(coordinator.hatch_rest_device, "turn_power_off") as turn_off:
        await switch.async_turn_off()
    turn_off.assert_awaited_once()
    unsubscribe()
    await coordinator.async_shutdown()


def test_advertisement_without_hatch_data(coordinator):
    """Advertisements can lack the manufacturer data."""
    info = MagicMock(manufacturer_data={}, source="a")
    coordinator.async_handle_advertisement(info, BluetoothChange.ADVERTISEMENT)
    assert coordinator.data is None


async def test_setup_listens_until_unloaded(
    hass: HomeAssistant, mock_config_entry, mock_ble_device, api
):
    """The real setup path registers for advertisements, and unload stops it."""
    mock_config_entry.add_to_hass(hass)
    stop = MagicMock()
    with (
        patch.object(
            bluetooth, "async_ble_device_from_address", return_value=mock_ble_device
        ),
        patch.object(
            bluetooth, "async_register_callback", return_value=stop
        ) as register,
        patch("custom_components.hatch_rest.PyHatchBabyRestAsync", return_value=api),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        _, handle, matcher, _ = register.call_args.args
        assert matcher == {"address": ADDRESS, "connectable": False}

        entity_ids = hass.states.async_entity_ids("switch")
        assert [hass.states.get(e).state for e in entity_ids] == ["off"]
        handle(service_info(LIVE), BluetoothChange.ADVERTISEMENT)
        await hass.async_block_till_done()
        assert [hass.states.get(e).state for e in entity_ids] == ["on"]
        player = hass.states.get(hass.states.async_entity_ids("media_player")[0])
        assert player.state == "playing"
        assert player.attributes["source"] == "Twinkle"

        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
        stop.assert_called_once()
