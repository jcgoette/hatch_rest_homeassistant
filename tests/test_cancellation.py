"""Tests for commands that are cancelled, for example by an automation restarting."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.hatch_rest.api import PyHatchBabyRestAsync

API = "custom_components.hatch_rest.api"
FEEDBACK = bytearray.fromhex("546b2cf94343c779d730530e2c500165")


@pytest.fixture
def client() -> AsyncMock:
    """Create a connected client."""
    client = AsyncMock(is_connected=True)
    client.read_gatt_char.return_value = FEEDBACK
    return client


@pytest.mark.parametrize("waiting", [False, True])
async def test_cancelled_while_connecting(mock_ble_device, client, waiting):
    """Commands that are waiting or sent later must still work."""
    api = PyHatchBabyRestAsync(mock_ble_device)
    started = asyncio.Event()

    async def connect(*_, **__):
        if not started.is_set():
            started.set()
            await asyncio.Event().wait()
        return client

    with (
        patch(f"{API}.establish_connection", side_effect=connect),
        patch(f"{API}.asyncio.sleep", new_callable=AsyncMock),
    ):
        first = asyncio.create_task(api.turn_power_on())
        await started.wait()
        others = []
        if waiting:
            others = [asyncio.create_task(api.set_volume(v)) for v in (1, 2)]
            # asyncio.sleep is patched, so let them run up to the wait like this
            await asyncio.wait(others, timeout=0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        async with asyncio.timeout(2):
            await asyncio.gather(*others)
            await api.turn_power_off()
    assert api._active_operations == 0


async def test_cancelled_after_the_write(mock_ble_device, client):
    """The connection is released, because a proxy may only have one."""
    api = PyHatchBabyRestAsync(mock_ble_device)
    with (
        patch(f"{API}.establish_connection", return_value=client),
        patch(f"{API}.asyncio.sleep", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        await api.turn_power_on()
    client.disconnect.assert_awaited_once()
    assert api._active_operations == 0
