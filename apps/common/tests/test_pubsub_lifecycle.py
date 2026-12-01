import unittest
from unittest.mock import Mock

from asgiref.testing import ApplicationCommunicator
from channels.generic.websocket import JsonWebsocketConsumer
from django.test import override_settings

from common.utils.connection import Subscription
from common.websocket import SubscriptionWebsocketMixin


class SubscriptionTests(unittest.TestCase):
    def test_unsubscribe_after_retry_closes_the_replacement(self):
        publisher = Mock()
        first, replacement = Mock(), Mock()
        publisher._new_pubsub.return_value = replacement
        handle = Subscription(publisher, first)

        self.assertTrue(handle.retry())
        first.close.assert_called_once()
        handle.unsubscribe()
        replacement.close.assert_called_once()
        self.assertTrue(handle.unsubscribed)


class WebsocketCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(override_settings(CHANNEL_LAYERS={}))

    async def open_socket(self):
        subscription = Mock()

        class Consumer(SubscriptionWebsocketMixin, JsonWebsocketConsumer):
            def connect(self):
                self.register_subscription(subscription)
                self.accept()

        consumer = Consumer()
        app = ApplicationCommunicator(consumer, {'type': 'websocket', 'path': '/'})
        self.addAsyncCleanup(app.wait)
        self.addCleanup(app.stop, exceptions=False)
        await app.send_input({'type': 'websocket.connect'})
        self.assertEqual((await app.receive_output())['type'], 'websocket.accept')
        return app, consumer, subscription

    async def test_disconnect_and_finally_release_once(self):
        app, _, subscription = await self.open_socket()
        await app.send_input({'type': 'websocket.disconnect', 'code': 1000})
        await app.wait()
        subscription.unsubscribe.assert_called_once()

    async def test_cancellation_also_releases_a_late_registration(self):
        app, consumer, subscription = await self.open_socket()
        app.stop()
        await app.wait()
        subscription.unsubscribe.assert_called_once()

        late = Mock()
        consumer.register_subscription(late)
        late.unsubscribe.assert_called_once()
