"""In-memory channel layer that can be sent to from any thread.

``channels.layers.InMemoryChannelLayer`` keeps its messages in ``asyncio``
queues, which are bound to one event loop: a ``group_send`` made from another
thread (the lite profile's in-process Celery worker, through ``async_to_sync``)
enqueues the message but never wakes the consumer waiting on that queue.

This layer remembers the event loop its consumers run on and hands every send
over to that loop, so all queue and group state is only ever touched there.
It replaces Redis as the channel layer for a single server process.
"""

from __future__ import annotations

import asyncio

from channels.layers import InMemoryChannelLayer


class ThreadSafeInMemoryChannelLayer(InMemoryChannelLayer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._consumer_loop: asyncio.AbstractEventLoop | None = None

    def _adopt_consumer_loop(self) -> None:
        loop = asyncio.get_running_loop()
        current = self._consumer_loop
        if current is None or current.is_closed() or not current.is_running():
            self._consumer_loop = loop

    async def _run_on_consumer_loop(self, method, *args):
        loop = self._consumer_loop
        if (
            loop is None
            or loop is asyncio.get_running_loop()
            or loop.is_closed()
            or not loop.is_running()
        ):
            return await method(*args)
        future = asyncio.run_coroutine_threadsafe(method(*args), loop)
        return await asyncio.wrap_future(future)

    async def receive(self, channel):
        self._adopt_consumer_loop()
        return await super().receive(channel)

    async def group_add(self, group, channel):
        self._adopt_consumer_loop()
        await super().group_add(group, channel)

    async def send(self, channel, message):
        await self._run_on_consumer_loop(super().send, channel, message)

    async def group_send(self, group, message):
        await self._run_on_consumer_loop(super().group_send, group, message)
