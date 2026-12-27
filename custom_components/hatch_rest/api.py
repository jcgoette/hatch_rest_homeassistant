"""pyhatchbabyrestasync.

Derived from kjoconnor's pyhatchbabyrest repo.
All rights reserved.
https://github.com/kjoconnor/pyhatchbabyrest/blob/master/LICENSE

"""

import asyncio
from datetime import datetime
import logging
from time import monotonic

from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BleakAbortedError,
    BleakClientWithServiceCache,
    BleakConnectionError,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)

from homeassistant.exceptions import HomeAssistantError

from .const import CHAR_FEEDBACK, CHAR_TX, PyHatchBabyRestSound

_LOGGER = logging.getLogger(__name__)

WRITE_ATTEMPTS = 2

# How long broadcasts must keep an earlier time before it counts as a clock change, and
# how closely they must follow real time meanwhile (seconds)
CLOCK_RESET_DELAY = 10
CLOCK_RESET_TOLERANCE = 5


class HatchRestError(HomeAssistantError):
    """Raised when the Hatch Rest cannot be reached or gives a bad response."""


def _assert_value(check_val: list[str], index: int, assert_val: str):
    if check_val[index] != assert_val:
        raise ValueError(f'response[{index}] "{check_val[index]}" != "{assert_val}"')


def _is_power_on(power_byte: int) -> bool:
    """Return whether the power byte means the device is on."""
    return not power_byte & 0b11000000


class PyHatchBabyRestAsync:
    """An asynchronous interface to a Hatch Rest device using bleak."""

    def __init__(self, ble_device: BLEDevice) -> None:
        """Init PyHatchBabyRestAsync."""
        self.device = ble_device
        self.address = ble_device.address

        self._client: BleakClientWithServiceCache | None = None
        self._active_operations: int = 0

        # connection synchronization primitizes / state
        self._connection_cv = asyncio.Condition()
        self._connecting: bool = False
        self._connect_cancelled: bool = False

        # cached device state
        self.color: tuple[int, int, int] | None = None
        self.brightness: int | None = None
        self.sound: PyHatchBabyRestSound | None = None
        self.volume: int | None = None
        self.power: bool | None = None

        # device clock (seconds) at the time of the cached state
        self._state_time: int | None = None
        self._state_from_advertisement: bool = False
        # last advertisement, by Bluetooth source
        self._last_advertisements: dict[str, bytes] = {}
        # (device time, local time) of the first out-of-date advertisement, by source
        self._out_of_date: dict[str, tuple[int, float]] = {}

    def _set_active_operations(self, amount: int):
        """Change the number of running tasks."""
        if amount > 0:
            _LOGGER.debug("Incrementing self._active_operations by %d", amount)
            self._active_operations += 1
        if amount < 0:
            _LOGGER.debug("Decrementing self._active_operations by %d", abs(amount))
            self._active_operations -= 1
        _LOGGER.debug("self._active_operations = %d", self._active_operations)

    def _clock_was_reset(self, time: int, source: str) -> bool:
        """Return whether an out-of-date advertisement means the clock was changed.

        Late advertisements also have an earlier time, but they stop within seconds.
        After a change, the earlier time keeps running at normal speed.
        """
        now = monotonic()
        first_time, first_seen = self._out_of_date.setdefault(source, (time, now))
        elapsed = now - first_seen
        if abs(time - first_time - elapsed) > CLOCK_RESET_TOLERANCE:
            self._out_of_date[source] = (time, now)
            return False
        return elapsed >= CLOCK_RESET_DELAY

    def update_from_advertisement(self, data: bytes, source: str) -> bool:
        """Update the cached state from the device's manufacturer data.

        Unlike CHAR_FEEDBACK, this is live: it includes changes made with the buttons
        or the Hatch app. The layout is:

            ? T <time: 4> C <r g b brightness> S <sound volume> E <5> P <power> e <1>

        :param data: The manufacturer data.
        :param source: The Bluetooth adapter or proxy it came from.
        :returns: Whether the advertisement was used.
        """
        if (
            len(data) < 22
            or data[1:2] != b"T"
            or data[6:7] != b"C"
            or data[11:12] != b"S"
            or data[20:21] != b"P"
        ):
            _LOGGER.debug("Ignoring unknown advertisement: %s", data.hex())
            return False

        # A proxy can repeat manufacturer data it received a while ago
        if self._last_advertisements.get(source) == data:
            return False
        self._last_advertisements[source] = data

        time = int.from_bytes(data[2:6], "big")
        if self._state_time is not None and time < self._state_time:
            if not self._clock_was_reset(time, source):
                return False
            _LOGGER.debug("Device clock went back to %d", time)
        self._out_of_date.clear()
        self._state_time = time
        self._state_from_advertisement = True

        self.color = (data[7], data[8], data[9])
        self.brightness = data[10]
        try:
            self.sound = PyHatchBabyRestSound(data[12])
        except ValueError:
            _LOGGER.debug("Unknown sound: %d", data[12])
            self.sound = None
        self.volume = data[13]
        self.power = _is_power_on(data[21])
        return True

    def _client_disconnected(self, client: BleakClientWithServiceCache) -> None:
        """Callback for when the client disconnects."""
        _LOGGER.debug("API client has successfully disconnected")
        self._client = None

    async def _client_connect(self) -> None:
        """Connect to the device."""
        async with self._connection_cv:
            if self._client and self._client.is_connected:
                _LOGGER.debug(
                    "self._client = %s and and self._client.is_connected = %s -- using existing connection",
                    self._client,
                    self._client.is_connected,
                )
                return

            while self._connecting:
                _LOGGER.debug(
                    "self._connecting = %s -- wait for connection to establish",
                    self._connecting,
                )
                await self._connection_cv.wait()
                # Share the result, unless that attempt was cancelled
                if not self._connecting and not self._connect_cancelled:
                    return

            _LOGGER.debug("No existing connection -- setting self._connecting = True")
            self._connecting = True
            self._connect_cancelled = False

        client = None
        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                self.device,
                self.device.address,
                disconnected_callback=self._client_disconnected,
            )
            _LOGGER.debug("Client connected: %s", client.is_connected)

        except (
            BleakNotFoundError,
            BleakOutOfConnectionSlotsError,
            BleakAbortedError,
            BleakConnectionError,
            Exception,  # noqa: BLE001
        ) as e:
            _LOGGER.warning("Exception during _client_connect -- %r", e)

        except asyncio.CancelledError:
            self._connect_cancelled = True
            raise

        finally:
            # Also when cancelled, or every later command would wait forever
            self._connecting = False
            self._client = client
            async with self._connection_cv:
                self._connection_cv.notify_all()

    async def _client_disconnect(self) -> None:
        """Disconnect from the device."""
        if self._client and self._active_operations == 0:
            # if self._client:
            _LOGGER.debug(
                "self._client = %s and self._running_tasks = %d, attempting to disconnect",
                # "self._client = %s, attempting to disconnect",
                self._client,
                self._active_operations,
            )
            try:
                await self._client.disconnect()

            except (
                BleakNotFoundError,
                BleakOutOfConnectionSlotsError,
                BleakAbortedError,
                BleakConnectionError,
                Exception,  # noqa: BLE001
            ) as e:
                _LOGGER.warning("Exception during _client_disconnect -- %r", e)
        else:
            _LOGGER.debug(
                "self._client = %s and self._running_tasks = %d, cannot currently disconnect",
                # "self._client = %s, cannot currently disconnect",
                self._client,
                self._active_operations,
            )

    async def _write_command(self, command: str) -> None:
        """Write a command to the device, retrying once if the write fails.

        Commands set absolute values, so sending one twice is harmless.
        """
        for attempt in range(1, WRITE_ATTEMPTS + 1):
            # establish_connection does its own retries, so a failure to connect is final
            await self._client_connect()
            if self._client is None:
                raise HatchRestError(f"Could not connect to Hatch Rest {self.address}")
            try:
                await self._client.write_gatt_char(
                    char_specifier=CHAR_TX,
                    data=bytearray(command, "utf-8"),
                    response=True,
                )
            except Exception as e:
                if attempt == WRITE_ATTEMPTS:
                    raise HatchRestError(
                        f"Failed to send command to Hatch Rest {self.address}: {e!r}"
                    ) from e
                _LOGGER.debug("Write failed, trying again -- %r", e)
            else:
                return

    async def _send_command(self, command: str):
        """Send a command do the device.

        :param command: The command to send.
        :raises HatchRestError: The command could not be sent, or the state could not
            be read back afterwards.
        """
        if log_timing := _LOGGER.isEnabledFor(logging.DEBUG):
            start = monotonic()
            _LOGGER.debug("Started _send_command at %s", datetime.now().isoformat())

        self._set_active_operations(1)
        try:
            await self._write_command(command)
            # seemingly need some time for Hatch Rest to "catch up"
            await asyncio.sleep(1)
        except BaseException:
            # refresh_data won't run, so release the connection here
            self._set_active_operations(-1)
            await self._client_disconnect()
            raise
        self._set_active_operations(-1)

        await self.refresh_data(after_command=True)

        if log_timing:
            _LOGGER.debug(
                "Finished _send_command at %s (total of %.3f seconds)",
                datetime.now().isoformat(),
                monotonic() - start,  # pyright: ignore[reportPossiblyUnboundVariable]
            )

    async def refresh_data(self, after_command: bool = False):
        """Refresh data from Hatch Rest device.

        :param after_command: Whether a command was just sent, so the state is current.
        :raises HatchRestError: The state could not be read.
        """
        if log_timing := _LOGGER.isEnabledFor(logging.DEBUG):
            start = monotonic()
            _LOGGER.debug("Started refresh_data at %s", datetime.now().isoformat())

        self._set_active_operations(1)
        try:
            await self._client_connect()
            if self._client is None:
                raise HatchRestError(f"Could not connect to Hatch Rest {self.address}")

            raw_char_read = await self._client.read_gatt_char(CHAR_FEEDBACK)
            _LOGGER.debug("Raw char read from refresh_data: %s", raw_char_read)

            response = [hex(x) for x in raw_char_read]

            # Make sure the data is where we think it is
            _assert_value(response, 5, "0x43")  # color
            _assert_value(response, 10, "0x53")  # audio
            _assert_value(response, 13, "0x50")  # power

            red, green, blue, brightness = [int(x, 16) for x in response[6:10]]

            sound = PyHatchBabyRestSound(int(response[11], 16))
            volume = int(response[12], 16)

            power = _is_power_on(raw_char_read[14])

            # Without a command, this can be much older than the last advertisement
            if raw_char_read[0:1] == b"T":
                time = int.from_bytes(raw_char_read[1:5], "big")
                if (
                    not after_command
                    and self._state_from_advertisement
                    and self._state_time is not None
                    and time < self._state_time
                ):
                    _LOGGER.debug("Ignoring out-of-date state from refresh_data")
                    return
                self._state_time = time
                self._state_from_advertisement = False
                self._out_of_date.clear()

            self.color = (red, green, blue)
            _LOGGER.debug("refresh_data color: %s", self.color)
            self.brightness = brightness
            _LOGGER.debug("refresh_data brightness: %s", self.brightness)
            self.sound = sound
            _LOGGER.debug("refresh_data sound: %s", self.sound)
            self.volume = volume
            _LOGGER.debug("refresh_data volume: %s", self.volume)
            self.power = power
            _LOGGER.debug("refresh_data power: %s", self.power)

        except HatchRestError:
            raise
        except Exception as e:
            raise HatchRestError(
                f"Failed to read state from Hatch Rest {self.address}: {e!r}"
            ) from e
        finally:
            self._set_active_operations(-1)
            await self._client_disconnect()

        if log_timing:
            _LOGGER.debug(
                "Finished refresh_data at %s (total of %.3f seconds)",
                datetime.now().isoformat(),
                monotonic() - start,  # pyright: ignore[reportPossiblyUnboundVariable]
            )

    async def turn_power_on(self):
        """Power on the Hatch Rest device."""
        command = f"SI{1:02x}"
        _LOGGER.debug("API command: turn_power_on")
        await self._send_command(command)

    async def turn_power_off(self):
        """Power off the Hatch Rest device."""
        command = f"SI{0:02x}"
        _LOGGER.debug("API command: turn_power_off")
        await self._send_command(command)

    async def set_sound(self, sound: int):
        """Set the sound of the Hatch Rest device."""
        command = f"SN{sound:02x}"
        _LOGGER.debug("API command: set_sound to %s", command)
        return await self._send_command(command)

    async def set_volume(self, volume: int):
        """Set the volume of the Hatch Rest device."""
        command = f"SV{volume:02x}"
        _LOGGER.debug("API command: set_volume to %s", command)
        return await self._send_command(command)

    async def set_color(self, red: int, green: int, blue: int):
        """Set the color of the Hatch Rest device."""
        command = f"SC{red:02x}{green:02x}{blue:02x}{self.brightness:02x}"
        _LOGGER.debug("API command: set_color to %s", command)
        return await self._send_command(command)

    async def set_brightness(self, brightness: int):
        """Set the brightness of the Hatch Rest device."""
        if self.color:
            command = f"SC{self.color[0]:02x}{self.color[1]:02x}{self.color[2]:02x}{brightness:02x}"
        _LOGGER.debug("API command: set_brightness to %s", command)
        return await self._send_command(command)

    @property
    def name(self):
        """Return the name of the Hatch Rest device."""
        return self.device.name
