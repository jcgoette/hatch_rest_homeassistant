"""Tests for Hatch Rest API."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BleakConnectionError,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
)

from custom_components.hatch_rest.api import PyHatchBabyRestAsync, _assert_value
from custom_components.hatch_rest.const import CHAR_TX, PyHatchBabyRestSound


class TestAssertValue:
    """Tests for _assert_value helper."""

    def test_assert_value_passes(self):
        """Test assertion passes with matching value."""
        values = ["0x00", "0x43", "0x53"]
        _assert_value(values, 1, "0x43")  # Should not raise

    def test_assert_value_fails(self):
        """Test assertion fails with mismatched value."""
        values = ["0x00", "0x43", "0x53"]
        with pytest.raises(ValueError, match='response\\[1\\] "0x43" != "0x99"'):
            _assert_value(values, 1, "0x99")


class TestPyHatchBabyRestAsync:
    """Tests for PyHatchBabyRestAsync."""

    @pytest.fixture
    def api(self, mock_ble_device: BLEDevice) -> PyHatchBabyRestAsync:
        """Create API instance."""
        return PyHatchBabyRestAsync(mock_ble_device)

    def test_init(self, api: PyHatchBabyRestAsync, mock_ble_device: BLEDevice):
        """Test API initialization."""
        assert api.device == mock_ble_device
        assert api.address == mock_ble_device.address
        assert api.color is None
        assert api.brightness is None
        assert api.sound is None
        assert api.volume is None
        assert api.power is None

    def test_name_property(self, api: PyHatchBabyRestAsync):
        """Test name property returns device name."""
        assert api.name == "Hatch Rest"

    @pytest.mark.asyncio
    async def test_client_connect_success(self, api: PyHatchBabyRestAsync):
        """Test successful client connection."""
        mock_client = MagicMock()
        mock_client.is_connected = True

        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            await api._client_connect()
            assert api._client == mock_client

    @pytest.mark.asyncio
    async def test_client_connect_failure(self, api: PyHatchBabyRestAsync):
        """Test client connection failure is handled."""
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            side_effect=BleakConnectionError("Connection failed"),
        ):
            await api._client_connect()
            assert api._client is None

    @pytest.mark.asyncio
    async def test_client_disconnect_when_idle(self, api: PyHatchBabyRestAsync):
        """Test client disconnects when no active operations."""
        mock_client = AsyncMock()
        mock_client.disconnect = AsyncMock()
        api._client = mock_client
        api._active_operations = 0

        await api._client_disconnect()
        mock_client.disconnect.assert_called_once()

    @pytest.mark.asyncio
    async def test_client_no_disconnect_when_busy(self, api: PyHatchBabyRestAsync):
        """Test client doesn't disconnect with active operations."""
        mock_client = AsyncMock()
        mock_client.disconnect = AsyncMock()
        api._client = mock_client
        api._active_operations = 1

        await api._client_disconnect()
        mock_client.disconnect.assert_not_called()

    @pytest.mark.asyncio
    async def test_refresh_data_parses_response(self, api: PyHatchBabyRestAsync):
        """Test refresh_data correctly parses device response."""
        # Simulated raw response from device
        # Format: [..., 0x43, R, G, B, brightness, 0x53, sound, volume, 0x50, power_byte]
        raw_response = bytearray(
            [
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,  # padding (indices 0-4)
                0x43,  # color marker (index 5)
                0xFF,
                0x80,
                0x40,
                0x64,  # R, G, B, brightness (indices 6-9)
                0x53,  # audio marker (index 10)
                0x05,
                0x64,  # sound (ocean=5), volume (100) (indices 11-12)
                0x50,  # power marker (index 13)
                0x00,  # power byte (on when bit not set) (index 14)
            ]
        )

        mock_client = AsyncMock()
        mock_client.read_gatt_char = AsyncMock(return_value=raw_response)
        api._client = mock_client

        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "_client_disconnect", new_callable=AsyncMock):
                await api.refresh_data()

        assert api.color == (255, 128, 64)
        assert api.brightness == 100
        assert api.sound == PyHatchBabyRestSound.ocean
        assert api.volume == 100
        assert api.power is True

    @pytest.mark.asyncio
    async def test_turn_power_on(self, api: PyHatchBabyRestAsync):
        """Test turn_power_on sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.turn_power_on()
            mock_send.assert_called_once_with("SI01")

    @pytest.mark.asyncio
    async def test_turn_power_off(self, api: PyHatchBabyRestAsync):
        """Test turn_power_off sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.turn_power_off()
            mock_send.assert_called_once_with("SI00")

    @pytest.mark.asyncio
    async def test_set_sound(self, api: PyHatchBabyRestAsync):
        """Test set_sound sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.set_sound(PyHatchBabyRestSound.rain)
            mock_send.assert_called_once_with("SN07")  # rain = 7

    @pytest.mark.asyncio
    async def test_set_volume(self, api: PyHatchBabyRestAsync):
        """Test set_volume sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.set_volume(128)
            mock_send.assert_called_once_with("SV80")  # 128 in hex

    @pytest.mark.asyncio
    async def test_set_color(self, api: PyHatchBabyRestAsync):
        """Test set_color sends correct command."""
        api.brightness = 100
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.set_color(255, 128, 64)
            mock_send.assert_called_once_with("SCff804064")

    @pytest.mark.asyncio
    async def test_set_brightness(self, api: PyHatchBabyRestAsync):
        """Test set_brightness sends correct command."""
        api.color = (255, 128, 64)
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.set_brightness(200)
            mock_send.assert_called_once_with("SCff8040c8")  # 200 in hex = c8

    @pytest.mark.asyncio
    async def test_send_command_writes_to_characteristic(
        self, api: PyHatchBabyRestAsync
    ):
        """Test _send_command writes to correct characteristic."""
        mock_client = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()
        api._client = mock_client

        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "refresh_data", new_callable=AsyncMock):
                with patch("asyncio.sleep", new_callable=AsyncMock):
                    await api._send_command("SI01")

        mock_client.write_gatt_char.assert_called_once_with(
            char_specifier=CHAR_TX,
            data=bytearray("SI01", "utf-8"),
            response=True,
        )

    def test_active_operations_tracking(self, api: PyHatchBabyRestAsync):
        """Test active operations counter."""
        assert api._active_operations == 0
        api._set_active_operations(1)
        assert api._active_operations == 1
        api._set_active_operations(1)
        assert api._active_operations == 2
        api._set_active_operations(-1)
        assert api._active_operations == 1


class TestDisconnectedGuards:
    """Refresh and commands skip cleanly when the connection failed."""

    @pytest.fixture
    def api(self, mock_ble_device: BLEDevice) -> PyHatchBabyRestAsync:
        return PyHatchBabyRestAsync(mock_ble_device)

    @pytest.mark.asyncio
    async def test_refresh_data_no_client(self, api: PyHatchBabyRestAsync):
        api._client = None
        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            assert await api.refresh_data() is False
        assert api._active_operations == 0
        assert api.power is None

    @pytest.mark.asyncio
    async def test_refresh_data_short_response(self, api: PyHatchBabyRestAsync):
        mock_client = AsyncMock()
        mock_client.is_connected = True
        mock_client.read_gatt_char = AsyncMock(return_value=bytearray([0x43, 0x01]))
        api._client = mock_client
        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "_client_disconnect", new_callable=AsyncMock):
                await api.refresh_data()
        assert api._active_operations == 0
        assert api.power is None

    @pytest.mark.asyncio
    async def test_send_command_no_client(self, api: PyHatchBabyRestAsync):
        api._client = None
        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            await api._send_command("SI01")
        assert api._active_operations == 0


class TestSystemSimulation:
    """Simulate the failure modes seen on a two-Hatch BLE setup.

    Covers connect timeouts, exhausted connection slots, GATT read
    timeouts, and disconnects mid-refresh. None of these may log at
    WARNING or above, and cached state must survive a failed refresh.
    """

    @pytest.fixture
    def api(self, mock_ble_device: BLEDevice) -> PyHatchBabyRestAsync:
        return PyHatchBabyRestAsync(mock_ble_device)

    @pytest.mark.parametrize(
        "error",
        [
            BleakNotFoundError("device", "Failed to connect after 4 attempt(s)"),
            BleakOutOfConnectionSlotsError(
                "device", "No backend with an available connection slot"
            ),
            BleakConnectionError("Connection failed"),
        ],
    )
    @pytest.mark.asyncio
    async def test_refresh_after_connect_failure_is_quiet(
        self, api: PyHatchBabyRestAsync, error, caplog
    ):
        api.power = True
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            side_effect=error,
        ):
            with caplog.at_level(logging.WARNING):
                await api.refresh_data()
        assert api._client is None
        assert api._active_operations == 0
        assert api.power is True  # cached state survives
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.asyncio
    async def test_refresh_gatt_timeout_is_quiet(
        self, api: PyHatchBabyRestAsync, caplog
    ):
        mock_client = AsyncMock()
        mock_client.is_connected = True
        mock_client.read_gatt_char = AsyncMock(
            side_effect=TimeoutError("Timeout waiting for BluetoothGATTReadResponse")
        )
        api._client = mock_client
        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "_client_disconnect", new_callable=AsyncMock):
                with caplog.at_level(logging.WARNING):
                    await api.refresh_data()
        assert api._active_operations == 0
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.asyncio
    async def test_disconnect_mid_refresh_is_quiet(
        self, api: PyHatchBabyRestAsync, caplog
    ):
        mock_client = AsyncMock()
        mock_client.is_connected = True

        async def drop(*args, **kwargs):
            api._client_disconnected(mock_client)
            raise BleakConnectionError("Not connected")

        mock_client.read_gatt_char = AsyncMock(side_effect=drop)
        api._client = mock_client
        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "_client_disconnect", new_callable=AsyncMock):
                with caplog.at_level(logging.WARNING):
                    await api.refresh_data()
        assert api._client is None
        assert api._active_operations == 0
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.asyncio
    async def test_two_hatches_refresh_concurrently(self, mock_ble_device, caplog):
        """Both rooms polling at once, one unreachable, stays quiet."""
        eden = PyHatchBabyRestAsync(mock_ble_device)
        wesley = PyHatchBabyRestAsync(mock_ble_device)
        raw = bytearray(
            [0, 0, 0, 0, 0, 0x43, 255, 128, 64, 100, 0x53, 5, 100, 0x50, 0]
        )
        mock_client = AsyncMock()
        mock_client.is_connected = True
        mock_client.read_gatt_char = AsyncMock(return_value=raw)
        wesley._client = mock_client

        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            side_effect=BleakOutOfConnectionSlotsError(
                "device", "No backend with an available connection slot"
            ),
        ):
            with patch.object(wesley, "_client_connect", new_callable=AsyncMock):
                with patch.object(
                    wesley, "_client_disconnect", new_callable=AsyncMock
                ):
                    with caplog.at_level(logging.WARNING):
                        await asyncio.gather(
                            eden.refresh_data(), wesley.refresh_data()
                        )
        assert eden.power is None
        assert wesley.power is True
        assert eden._active_operations == 0
        assert wesley._active_operations == 0
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


class TestRefreshReturnValue:
    """refresh_data reports success and never half-updates state."""

    @pytest.fixture
    def api(self, mock_ble_device: BLEDevice) -> PyHatchBabyRestAsync:
        return PyHatchBabyRestAsync(mock_ble_device)

    @pytest.mark.asyncio
    async def test_refresh_success_returns_true(self, api: PyHatchBabyRestAsync):
        raw = bytearray(
            [0, 0, 0, 0, 0, 0x43, 255, 128, 64, 100, 0x53, 5, 100, 0x50, 0]
        )
        mock_client = AsyncMock()
        mock_client.is_connected = True
        mock_client.read_gatt_char = AsyncMock(return_value=raw)
        api._client = mock_client
        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "_client_disconnect", new_callable=AsyncMock):
                assert await api.refresh_data() is True

    @pytest.mark.asyncio
    async def test_bad_response_leaves_state_untouched(
        self, api: PyHatchBabyRestAsync
    ):
        api.color = (1, 2, 3)
        api.power = True
        # Valid markers, invalid sound value (0xFF) late in the parse.
        raw = bytearray(
            [0, 0, 0, 0, 0, 0x43, 9, 9, 9, 9, 0x53, 0xFF, 9, 0x50, 0]
        )
        mock_client = AsyncMock()
        mock_client.is_connected = True
        mock_client.read_gatt_char = AsyncMock(return_value=raw)
        api._client = mock_client
        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "_client_disconnect", new_callable=AsyncMock):
                assert await api.refresh_data() is False
        assert api.color == (1, 2, 3)
        assert api.power is True

    @pytest.mark.asyncio
    async def test_skipped_command_does_not_refresh(
        self, api: PyHatchBabyRestAsync
    ):
        api._client = None
        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(
                api, "refresh_data", new_callable=AsyncMock
            ) as mock_refresh:
                await api._send_command("SI01")
        mock_refresh.assert_not_called()
