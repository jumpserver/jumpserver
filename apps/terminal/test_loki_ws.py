import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from asgiref.testing import ApplicationCommunicator
from django.test import SimpleTestCase, override_settings

from terminal.ws import LokiTailWebsocket


class Tail:
    def __init__(self, *, late_message: bool = False) -> None:
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.messages: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.late_message = late_message

    @asynccontextmanager
    async def open(self) -> AsyncIterator['Tail']:
        try:
            self.started.set()
            yield self
        finally:
            self.closed.set()

    async def __aiter__(self) -> AsyncIterator[str]:
        try:
            while True:
                message = await self.messages.get()
                if isinstance(message, Exception):
                    raise message
                yield message
        except asyncio.CancelledError:
            if self.late_message:
                yield 'stale'
            raise


@override_settings(CHANNEL_LAYERS={}, LOKI_BASE_URL='https://loki.invalid')
class LokiTailWebsocketTests(SimpleTestCase):
    async def connect(self, *, admin: bool = True, authenticated: bool = True) -> ApplicationCommunicator:
        user = SimpleNamespace(is_authenticated=authenticated, is_superuser=admin)
        socket = ApplicationCommunicator(LokiTailWebsocket.as_asgi(), {'type': 'websocket', 'user': user})
        await socket.send_input({'type': 'websocket.connect'})
        event = await socket.receive_output()
        self.assertEqual(event['type'], 'websocket.accept' if admin and authenticated else 'websocket.close')
        return socket

    async def subscribe(self, socket: ApplicationCommunicator, tail: Tail, search: str = '') -> None:
        content = json.dumps({'components': 'core|jms_core', 'search': search})
        await socket.send_input({'type': 'websocket.receive', 'text': content})
        await asyncio.wait_for(tail.started.wait(), 2)

    async def disconnect(self, socket: ApplicationCommunicator) -> None:
        await socket.send_input({'type': 'websocket.disconnect', 'code': 1000})
        await socket.wait()

    async def test_only_authenticated_admins_are_accepted(self) -> None:
        await self.disconnect(await self.connect(admin=False))
        await self.disconnect(await self.connect(authenticated=False))

    async def test_replace_idle_tail_and_discard_late_messages(self) -> None:
        first, second = Tail(late_message=True), Tail()
        with patch('websockets.legacy.client.connect', side_effect=[first.open(), second.open()]) as connect:
            socket = await self.connect()
            await self.subscribe(socket, first)
            await self.subscribe(socket, second, 'new')
            self.assertTrue(first.closed.is_set())
            self.assertFalse(second.closed.is_set())
            url = urlsplit(connect.call_args.args[0])
            self.assertEqual((url.scheme, url.netloc, url.path), ('wss', 'loki.invalid', '/loki/api/v1/tail'))
            self.assertEqual(parse_qs(url.query), {
                'query': [LokiTailWebsocket.create_loki_query('core|jms_core', 'new')], 'limit': ['100'],
            })
            second.messages.put_nowait('current')
            self.assertEqual((await socket.receive_output())['text'], 'current')
            await self.disconnect(socket)
            self.assertTrue(second.closed.is_set())

    async def test_asgi_cancellation_closes_idle_tail_without_disconnect(self) -> None:
        tail = Tail()
        with patch('websockets.legacy.client.connect', return_value=tail.open()):
            socket = await self.connect()
            await self.subscribe(socket, tail)
            socket.future.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await socket.future
            self.assertTrue(tail.closed.is_set())

    async def test_upstream_and_send_failures_close_tail_and_allow_retry(self) -> None:
        upstream, downstream, retry = Tail(), Tail(), Tail()
        with patch('websockets.legacy.client.connect', side_effect=[upstream.open(), downstream.open(), retry.open()]):
            socket = await self.connect()
            await self.subscribe(socket, upstream)
            upstream.messages.put_nowait(OSError())
            await asyncio.wait_for(upstream.closed.wait(), 2)
            with patch.object(LokiTailWebsocket, 'send', side_effect=OSError()):
                await self.subscribe(socket, downstream)
                downstream.messages.put_nowait('unavailable')
                await asyncio.wait_for(downstream.closed.wait(), 2)
            await self.subscribe(socket, retry)
            retry.messages.put_nowait('ready')
            self.assertEqual((await socket.receive_output())['text'], 'ready')
            await self.disconnect(socket)
            self.assertTrue(retry.closed.is_set())

    async def test_cancellation_during_switch_waits_for_closing_handshake(self) -> None:
        tail = Tail()
        closing, release = asyncio.Event(), asyncio.Event()

        @asynccontextmanager
        async def slow_close() -> AsyncIterator[Tail]:
            async with tail.open():
                try:
                    yield tail
                finally:
                    closing.set()
                    await release.wait()

        with patch('websockets.legacy.client.connect', return_value=slow_close()) as connect:
            socket = await self.connect()
            await self.subscribe(socket, tail)
            await socket.send_input({'type': 'websocket.receive', 'text': '{"search":"next"}'})
            await asyncio.wait_for(closing.wait(), 2)
            socket.future.cancel()
            await asyncio.sleep(0)
            self.assertFalse(tail.closed.is_set())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(socket.future, 2)
            self.assertTrue(tail.closed.is_set())
            connect.assert_called_once()
