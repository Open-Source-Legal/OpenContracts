"""``WebsocketCommunicator`` with timeouts that survive a loaded CI runner.

Channels defaults every wait to one second. Under ``pytest -n`` a handshake
that checks permissions in the database can take longer, and the test then
fails with ``CancelledError``. Only the defaults change: an explicit
``timeout=`` is honoured.

A refused ``connect`` also ends the consumer, as a server does. It answers before it
stores the refusal for the audit trail, and that must not run into the end of the test.
"""

from typing import Any

from channels.testing import WebsocketCommunicator as ChannelsWebsocketCommunicator

# A ceiling on a hung consumer, not a wait: a reply returns as soon as it lands.
WEBSOCKET_TEST_TIMEOUT_SECONDS = 30


class WebsocketCommunicator(ChannelsWebsocketCommunicator):
    async def connect(self, timeout: float = WEBSOCKET_TEST_TIMEOUT_SECONDS) -> Any:
        connected, detail = await super().connect(timeout)
        if not connected:
            await self.disconnect(timeout=timeout)
        return connected, detail

    async def receive_from(
        self, timeout: float = WEBSOCKET_TEST_TIMEOUT_SECONDS
    ) -> Any:
        return await super().receive_from(timeout)

    async def receive_json_from(
        self, timeout: float = WEBSOCKET_TEST_TIMEOUT_SECONDS
    ) -> Any:
        return await super().receive_json_from(timeout)

    async def receive_output(
        self, timeout: float = WEBSOCKET_TEST_TIMEOUT_SECONDS
    ) -> Any:
        return await super().receive_output(timeout)

    async def disconnect(
        self, code: int = 1000, timeout: float = WEBSOCKET_TEST_TIMEOUT_SECONDS
    ) -> None:
        await super().disconnect(code, timeout)
