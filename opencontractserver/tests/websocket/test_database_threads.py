"""WebSockets must not share one thread for their database work."""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import psycopg2
import pytest
from asgiref.sync import sync_to_async
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from config.websocket.database_threads import (
    _keep_connections_open,
    pin_to_database_thread,
    run_on_database_thread,
)
from config.websocket.middleware import WS_AUTH_SUBPROTOCOL
from opencontractserver.constants.websocket import WEBSOCKET_DATABASE_THREADS
from opencontractserver.tests.base import WebsocketFixtureBaseTestCase
from opencontractserver.tests.websocket_communicator import WebsocketCommunicator
from opencontractserver.utils.ids import to_global_id


class DatabaseThreadPoolTests(SimpleTestCase):
    async def _threads_used(self, sockets: int, calls: int) -> list[set[int]]:
        used: list[set[int]] = []

        async def app(scope, receive, send):
            used.append(
                {await sync_to_async(threading.get_ident)() for _ in range(calls)}
            )

        await asyncio.gather(
            *[pin_to_database_thread(app)({}, None, None) for _ in range(sockets)]
        )
        return used

    async def test_each_socket_keeps_one_thread_and_the_pool_is_bounded(self):
        used = await self._threads_used(sockets=WEBSOCKET_DATABASE_THREADS * 3, calls=3)

        self.assertTrue(all(len(threads) == 1 for threads in used))
        self.assertEqual(len(set.union(*used)), WEBSOCKET_DATABASE_THREADS)

    async def test_blocking_call_in_one_socket_does_not_delay_another(self):
        release = threading.Event()
        self.addCleanup(release.set)

        async def blocked(scope, receive, send):
            await sync_to_async(release.wait)(10)

        async def quick(scope, receive, send):
            await sync_to_async(time.sleep)(0)

        slow_socket = asyncio.create_task(
            pin_to_database_thread(blocked)({}, None, None)
        )
        await asyncio.sleep(0)
        await asyncio.wait_for(pin_to_database_thread(quick)({}, None, None), 5)

        self.assertFalse(slow_socket.done())
        release.set()
        await slow_socket

    async def test_detached_work_survives_the_socket_that_started_it(self):
        """Title generation may still be running when its socket has closed."""
        detached: list[asyncio.Task] = []
        socket_closed = asyncio.Event()

        async def title():
            await socket_closed.wait()
            return await sync_to_async(lambda: "saved")()

        async def app(scope, receive, send):
            await sync_to_async(time.sleep)(0)
            detached.append(asyncio.create_task(run_on_database_thread(title())))

        await pin_to_database_thread(app)({}, None, None)
        socket_closed.set()

        self.assertEqual(await detached[0], "saved")


class PoolThreadConnectionTests(TransactionTestCase):
    @override_settings(WEBSOCKET_CONN_MAX_AGE=60)
    def test_pool_threads_reuse_their_connection(self):
        def backend_pid_after_request_cleanup() -> int:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                (pid,) = cursor.fetchone()
            # What ``database_sync_to_async`` does after every call.
            connection.close_if_unusable_or_obsolete()
            return pid

        with ThreadPoolExecutor(1, initializer=_keep_connections_open) as thread:
            pids = {
                thread.submit(backend_pid_after_request_cleanup).result()
                for _ in range(3)
            }
            thread.submit(lambda: connection.close()).result()

        self.assertEqual(len(pids), 1)
        # Other threads keep the ordinary setting.
        self.assertEqual(connection.settings_dict["CONN_MAX_AGE"], 0)


@override_settings(USE_AUTH0=False)
@pytest.mark.django_db(transaction=True)
class BusySocketIsolationTests(WebsocketFixtureBaseTestCase):
    """Two real consumers, one of them stuck on a locked table."""

    def _connect_raw(self):
        """A connection Django does not manage, so async code may use it."""
        raw = psycopg2.connect(**connection.get_connection_params())
        self.addCleanup(raw.close)
        return raw

    async def _wait_until_blocked_on_lock(self) -> None:
        monitor = self._connect_raw()
        monitor.autocommit = True
        for _ in range(200):
            with monitor.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
                if cursor.fetchone()[0]:
                    return
            await asyncio.sleep(0.05)
        self.fail("The agent chat handshake never reached the locked table")

    def _socket(self, path: str) -> WebsocketCommunicator:
        return WebsocketCommunicator(
            self.application, path, subprotocols=[WS_AUTH_SUBPROTOCOL, self.token]
        )

    async def test_ping_answers_while_another_socket_waits_on_the_database(self):
        notifications = self._socket("ws/notification-updates/")
        self.assertTrue((await notifications.connect(timeout=10))[0])
        while (await notifications.receive_json_from(timeout=5))["type"] != "CONNECTED":
            pass

        blocker = self._connect_raw()
        with blocker.cursor() as cursor:
            cursor.execute("LOCK TABLE corpuses_corpus IN ACCESS EXCLUSIVE MODE")
        corpus = quote(to_global_id("CorpusType", self.corpus.id))
        chat = self._socket(f"ws/agent-chat/?corpus_id={corpus}")
        handshake = asyncio.create_task(chat.connect(timeout=30))
        try:
            await self._wait_until_blocked_on_lock()
            await notifications.send_to(json.dumps({"type": "ping"}))
            reply = await notifications.receive_json_from(timeout=5)
            self.assertEqual(reply["type"], "pong")
            self.assertFalse(handshake.done())
        finally:
            blocker.rollback()

        self.assertTrue((await handshake)[0])
        await chat.disconnect()
        await notifications.disconnect()
