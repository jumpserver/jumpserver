import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from asgiref.testing import ApplicationCommunicator
from django.test import SimpleTestCase, override_settings

from notifications import ws


@override_settings(CHANNEL_LAYERS={})
class SiteMessageSocketTests(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.publisher = Mock()
        self.subscription = self.publisher.subscribe.return_value
        self.subscription.unsubscribed = False
        self.messages = Mock()
        self.messages.get_user_unread_msgs_count.return_value = 1
        self.messages.get_user_display_msgs.side_effect = self._display
        self.enterContext(patch.object(ws, 'new_site_msg_chan', self.publisher))
        self.enterContext(patch.object(ws, 'SiteMessageUtil', self.messages))

    @staticmethod
    def _display(user_id: UUID) -> list[SimpleNamespace]:
        return [SimpleNamespace(as_data=lambda: {'recipient': str(user_id)})]

    async def connect(self, user: UUID, *, authenticated: bool = True) -> ApplicationCommunicator:
        scope = {'type': 'websocket', 'user': SimpleNamespace(id=user, is_authenticated=authenticated)}
        socket = ApplicationCommunicator(ws.SiteMsgWebsocket.as_asgi(), scope)
        await socket.send_input({'type': 'websocket.connect'})
        response = await socket.receive_output()
        self.assertEqual(response['type'], 'websocket.accept' if authenticated else 'websocket.close')
        if authenticated:
            await self.snapshot(socket, user)
        return socket

    async def snapshot(self, socket: ApplicationCommunicator, user: UUID, count: int = 1) -> None:
        for expected in (
            {'type': 'unread_count', 'unread_count': count},
            {'type': 'display', 'site_msg': {'recipient': str(user)}},
        ):
            event = await socket.receive_output()
            self.assertEqual(event['type'], 'websocket.send')
            self.assertEqual(json.loads(event['text']), expected)

    async def disconnect(self, socket: ApplicationCommunicator) -> None:
        await socket.send_input({'type': 'websocket.disconnect', 'code': 1000})
        await socket.wait()

    async def test_multi_tab_delivery_is_scoped_and_last_disconnect_releases_redis(self) -> None:
        user, other = uuid4(), uuid4()
        first, second, third = await asyncio.gather(self.connect(user), self.connect(user), self.connect(other))
        self.publisher.subscribe.assert_called_once()
        self.assertEqual(self.messages.create_site_msgs_for_user_if_need.call_count, 3)
        callback = self.publisher.subscribe.call_args.args[0]
        await asyncio.to_thread(callback, {'users': [str(user), str(user)]})
        await self.snapshot(first, user)
        await self.snapshot(second, user)
        self.assertTrue(await third.receive_nothing())
        await self.disconnect(first)
        await asyncio.to_thread(callback, {'users': [str(user), str(other)]})
        await self.snapshot(second, user)
        await self.snapshot(third, other)
        await self.disconnect(second)
        self.subscription.unsubscribe.assert_not_called()
        await self.disconnect(third)
        self.subscription.unsubscribe.assert_called_once()
        self.assertEqual(self.messages.create_site_msgs_for_user_if_need.call_count, 3)
        self.assertFalse(ws.SiteMessageSubscription._listeners)
        again = await self.connect(user)
        self.assertEqual(self.publisher.subscribe.call_count, 2)
        await self.disconnect(again)

    async def test_anonymous_never_subscribes(self) -> None:
        await self.disconnect(await self.connect(uuid4(), authenticated=False))
        self.publisher.subscribe.assert_not_called()
        self.messages.get_user_unread_msgs_count.assert_not_called()

    async def test_asgi_cancellation_during_subscribe_closes_late_handle(self) -> None:
        started, release, closed = threading.Event(), threading.Event(), threading.Event()

        def subscribe(callback: object) -> Mock:
            started.set()
            release.wait(3)
            return self.subscription

        self.publisher.subscribe.side_effect = subscribe
        self.subscription.unsubscribe.side_effect = closed.set
        scope = {'type': 'websocket', 'user': SimpleNamespace(id=uuid4(), is_authenticated=True)}
        socket = ApplicationCommunicator(ws.SiteMsgWebsocket.as_asgi(), scope)
        await socket.send_input({'type': 'websocket.connect'})
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            socket.future.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await socket.future
        finally:
            release.set()
        self.assertTrue(await asyncio.to_thread(closed.wait, 2))
        self.assertFalse(ws.SiteMessageSubscription._listeners)

    async def test_slow_tab_does_not_delay_other_users_and_bursts_are_coalesced(self) -> None:
        user, other = uuid4(), uuid4()
        slow = await self.connect(user)
        fast = await self.connect(other)
        started, release = threading.Event(), threading.Event()

        def count(uid: UUID) -> int:
            if uid == user:
                started.set()
                release.wait(3)
            return 2

        self.messages.get_user_unread_msgs_count.side_effect = count
        callback = self.publisher.subscribe.call_args.args[0]
        await asyncio.to_thread(callback, {'users': [str(user)]})
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            for _ in range(30):
                callback({'users': [str(user)]})
            callback({'users': [str(other)]})
            await self.snapshot(fast, other, 2)
        finally:
            release.set()
        await self.snapshot(slow, user, 2)
        await self.snapshot(slow, user, 2)
        self.assertTrue(await slow.receive_nothing())
        await self.disconnect(slow)
        await self.disconnect(fast)

    async def test_failed_refresh_does_not_stop_other_tabs_or_next_refresh(self) -> None:
        user = uuid4()
        socket = await self.connect(user)
        self.messages.get_user_unread_msgs_count.side_effect = [ValueError('transient'), 3]
        callback = self.publisher.subscribe.call_args.args[0]
        failed = threading.Event()
        with patch.object(ws.logger, 'exception', side_effect=lambda *_: failed.set()):
            callback({'users': [str(user)]})
            self.assertTrue(await asyncio.to_thread(failed.wait, 2))
        callback({'users': [str(user)]})
        await self.snapshot(socket, user, 3)
        socket.future.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await socket.future
        self.subscription.unsubscribe.assert_called_once()
        self.assertFalse(ws.SiteMessageSubscription._listeners)

    async def test_dispatch_schedules_once_per_tab_before_loop_drains(self) -> None:
        user = uuid4()
        socket = await self.connect(user)
        callback = self.publisher.subscribe.call_args.args[0]
        listener, = ws.SiteMessageSubscription._listeners[str(user)]
        with patch.object(listener, 'loop') as loop:
            for _ in range(100):
                callback({'users': [None, str(user), str(user)]})
            loop.call_soon_threadsafe.assert_called_once()
            loop.call_soon_threadsafe.call_args.args[0]()
        await self.snapshot(socket, user)
        await self.disconnect(socket)

    async def test_dead_listener_is_replaced_without_losing_previous_tabs(self) -> None:
        user = uuid4()
        first = await self.connect(user)
        self.subscription.unsubscribed = True
        replacement = Mock(unsubscribed=False)
        self.publisher.subscribe.return_value = replacement
        second = await self.connect(user)
        self.assertEqual(self.publisher.subscribe.call_count, 2)
        callback = self.publisher.subscribe.call_args.args[0]
        callback({'users': [str(user)]})
        await self.snapshot(first, user)
        await self.snapshot(second, user)
        await self.disconnect(first)
        replacement.unsubscribe.assert_not_called()
        await self.disconnect(second)
        replacement.unsubscribe.assert_called_once()

    def test_redis_notification_contains_only_identifiers(self) -> None:
        from notifications import signal_handlers

        user_id = uuid4()
        message = Mock(id=uuid4(), subject='private', message='not for pubsub')
        message.users.all.return_value.values_list.return_value = [user_id]
        with (
            patch('common.decorators.transaction.on_commit', side_effect=lambda callback: callback()),
            patch.object(signal_handlers, 'new_site_msg_chan', self.publisher),
        ):
            signal_handlers.on_site_message_create(sender=type(message), instance=message, created=True)
        self.publisher.publish.assert_called_once_with({'id': str(message.id), 'users': [str(user_id)]})
