"""The shared communicator outlasts a slow consumer and keeps explicit limits."""

import asyncio

from django.test import SimpleTestCase

from opencontractserver.tests.websocket_communicator import WebsocketCommunicator

# Longer than the one-second default that Channels ships with.
SLOW_REPLY_SECONDS = 1.2


async def slow_application(scope, receive, send) -> None:
    await receive()
    await asyncio.sleep(SLOW_REPLY_SECONDS)
    await send({"type": "websocket.accept"})
    await asyncio.sleep(SLOW_REPLY_SECONDS)
    await send({"type": "websocket.send", "text": '{"ok": true}'})
    await receive()


class WebsocketCommunicatorTimeoutTests(SimpleTestCase):
    async def test_defaults_wait_for_a_slow_consumer(self) -> None:
        communicator = WebsocketCommunicator(slow_application, "/ws/slow/")

        connected, _ = await communicator.connect()

        self.assertTrue(connected)
        self.assertEqual(await communicator.receive_json_from(), {"ok": True})
        await communicator.disconnect()

    async def test_explicit_timeout_is_honoured(self) -> None:
        communicator = WebsocketCommunicator(slow_application, "/ws/slow/")

        with self.assertRaises(TimeoutError):
            await communicator.connect(timeout=0.01)
