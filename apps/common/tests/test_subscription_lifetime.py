from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from weakref import WeakValueDictionary

from common.utils import connection


class _Payload(dict[str, object]):
    """A weak-referenceable stand-in for either the Redis or decoded message."""


class SubscriptionLifetimeTests(TestCase):
    def test_releases_payload_before_next_read_or_completion(self) -> None:
        for case in ('success', 'callback_error', 'decode_error', 'disconnect', 'subscribe'):
            with self.subTest(case=case):
                self._check_lifetime(case)

    def _check_lifetime(self, case: str) -> None:
        client = Mock(subscribed=True, connection=object())
        publisher = Mock(spec=connection.RedisPubSub, ch='test')
        subscription = connection.Subscription(publisher, client)
        live: WeakValueDictionary[str, _Payload] = WeakValueDictionary()
        events: list[str] = []

        def poll(timeout: float) -> _Payload | None:
            if client.get_message.call_count > 1:
                events.append('retained' if live else 'idle')
                subscription.unsubscribe()
                return None
            raw = _Payload(type='subscribe' if case == 'subscribe' else 'message', data=b'{}')
            live['raw'] = raw
            if case == 'disconnect':
                subscription.unsubscribe()
            return raw

        def decode(data: str) -> _Payload:
            if case == 'decode_error':
                raise ValueError('invalid payload')
            item = _Payload()
            live['item'] = item
            return item

        def receive(item: _Payload) -> None:
            events.append('receive')
            if case == 'callback_error':
                raise RuntimeError('handler failed')

        def error(raw: dict[str, object], item: _Payload | None) -> None:
            matches = raw is live.get('raw') and item is live.get('item')
            events.append('error' if matches else 'unexpected')

        def complete() -> None:
            events.append('retained' if live else 'complete')

        client.get_message.side_effect = poll
        with (
            patch.object(connection, 'json', SimpleNamespace(loads=decode)),
            patch.object(connection, 'safe_db_connection', nullcontext),
            patch.object(connection.logger, 'error'),
        ):
            subscription._handle_msg(receive, error, complete)

        expected = {
            'success': ['receive', 'idle', 'complete'],
            'callback_error': ['receive', 'error', 'idle', 'complete'],
            'decode_error': ['error', 'idle', 'complete'],
            'disconnect': ['complete'],
            'subscribe': ['idle', 'complete'],
        }
        self.assertEqual(events, expected[case])
        client.close.assert_called_once_with()
        publisher._new_pubsub.assert_not_called()

    def test_on_reconnect_runs_once_after_retry_and_skips_when_unsubscribed(self) -> None:
        client = Mock(subscribed=True, connection=object())
        recovered = Mock(subscribed=True, connection=object())
        publisher = Mock(spec=connection.RedisPubSub, ch='test')
        publisher._new_pubsub.return_value = recovered
        subscription = connection.Subscription(publisher, client)
        events: list[str] = []

        client.get_message.side_effect = RuntimeError('connection dropped')

        def recovered_poll(timeout: float) -> None:
            events.append('poll_recovered')
            subscription.unsubscribe()
            return None

        recovered.get_message.side_effect = recovered_poll

        def on_reconnect() -> None:
            events.append('reconnect')

        with (
            patch.object(connection, 'safe_db_connection', nullcontext),
            patch.object(connection.logger, 'error'),
            patch.object(connection.logger, 'info'),
        ):
            subscription._handle_msg(lambda item: None, None, lambda: events.append('complete'), on_reconnect=on_reconnect)

        self.assertEqual(events, ['reconnect', 'poll_recovered', 'complete'])
        publisher._new_pubsub.assert_called_once_with()

        # When unsubscribed during retry, on_reconnect must not run.
        client2 = Mock(subscribed=True, connection=object())
        publisher2 = Mock(spec=connection.RedisPubSub, ch='test')
        sub2 = connection.Subscription(publisher2, client2)
        reconnect_mock = Mock()

        def drop_and_stop(timeout: float) -> None:
            sub2.unsubscribe()
            raise RuntimeError('stopped during read')

        client2.get_message.side_effect = drop_and_stop
        with (
            patch.object(connection, 'safe_db_connection', nullcontext),
            patch.object(connection.logger, 'error'),
            patch.object(connection.logger, 'info'),
        ):
            sub2._handle_msg(lambda item: None, None, None, on_reconnect=reconnect_mock)

        reconnect_mock.assert_not_called()
