"""Publish text that arrives in small pieces at a steady pace."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)


class PacedText:
    """Joins the pieces that arrive within ``interval`` seconds into one message.

    A timer publishes them, so text does not wait for the next piece when the
    writer pauses. ``flush`` publishes at once; call it after the last piece and
    before any message that has to come after the text.

    The writer sends the complete text at the end. A failed publication is
    therefore logged and does not stop it.
    """

    def __init__(self, publish: Callable[[str], Awaitable[None]], interval: float):
        self._publish = publish
        self._interval = interval
        self._pending = ""
        self._timer: asyncio.Task[None] | None = None
        # Keeps the messages in order when the timer and a caller both flush.
        self._publishing = asyncio.Lock()

    def add(self, text: str) -> None:
        self._pending += text
        if self._timer is None or self._timer.done():
            self._timer = asyncio.create_task(self._publish_regularly())

    async def _publish_regularly(self) -> None:
        while self._pending:
            await asyncio.sleep(self._interval)
            await self.flush()

    async def flush(self) -> None:
        """Publish what is waiting, after anything that is being published."""
        async with self._publishing:
            text, self._pending = self._pending, ""
            if not text:
                return
            try:
                await self._publish(text)
            except Exception:
                logger.warning("Could not publish streamed text", exc_info=True)
