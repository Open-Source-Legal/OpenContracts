"""Test sockets tolerate a slow handshake (see the root ``conftest.py``)."""

import asyncio

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator

CHANNELS_DEFAULT_SECONDS = 1


# A plain function, because only pytest applies the fixture from conftest.py.
def test_handshake_may_take_longer_than_the_channels_default():
    async def slow_to_accept(scope, receive, send):
        await receive()
        await asyncio.sleep(CHANNELS_DEFAULT_SECONDS + 0.2)
        await send({"type": "websocket.accept"})

    async def connect():
        return await WebsocketCommunicator(slow_to_accept, "/").connect()

    assert async_to_sync(connect)() == (True, None)
