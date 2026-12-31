import shutil
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from copy import deepcopy
from functools import partial
from queue import Queue
from unittest.mock import Mock, patch
from uuid import uuid4

from django.conf import settings
from django.test import override_settings
from django_redis.pool import ConnectionFactory
from redis.exceptions import ConnectionError, ResponseError, TimeoutError

from common.utils.connection import RedisPubSub, Subscription, get_redis_client
from common.utils.lock import DistributedLock


class LocalCacheInvalidationTests(unittest.TestCase):
    def test_repeated_subscription_rejections_back_off_and_stop_on_unsubscribe(self) -> None:
        publisher = Mock(spec=RedisPubSub, ch=['a', 'b'])
        client = Mock(subscribed=True)
        client.get_message.side_effect = ResponseError('subscription rejected')
        publisher._new_pubsub.side_effect = [client, Mock(subscribed=False)]
        subscription = Subscription(publisher, client)
        waits: list[float] = []

        def wait(delay: float) -> bool:
            waits.append(delay)
            if len(waits) == 2:
                subscription.unsubscribe()
            return subscription.unsubscribed

        with (
            patch.object(subscription._stopped, 'wait', wait),
            patch('common.utils.connection.logger.error'),
            patch('common.utils.connection.random.uniform', return_value=0),
        ):
            subscription._handle_msg({'a': Mock(), 'b': Mock()}, None, None)
        self.assertEqual(waits, [2, 4])
        publisher._new_pubsub.assert_called_once_with()

    def test_only_local_caches_share_the_reader_and_node_updates_stay_scoped(self) -> None:
        from accounts.backends import vault_client
        from assets.models import Node
        from common.signal_handlers import subscribe_local_cache_invalidations
        from django.utils.functional import empty
        from orgs.models import Organization
        from terminal.connect_methods import ConnectMethodUtil

        with patch.object(RedisPubSub, 'subscribe_invalidations') as subscribe:
            subscribe_local_cache_invalidations(sender=type(self))
        subscribe.assert_called_once()
        handlers = subscribe.call_args.args[0]
        self.assertEqual(set(handlers), {
            'fm.orgs_mapping', 'fm.node_asset_mapping', 'fm.applet_host_change', 'refresh_vault',
        })

        self.enterContext(patch.object(Organization, 'orgs_mapping', {'org': object()}))
        self.enterContext(patch.object(ConnectMethodUtil, '_all_methods', {'os': object()}))
        self.enterContext(patch.object(vault_client, '_wrapped', object()))
        self.enterContext(patch.object(Node, 'orgid_nodekey_assetsid_mapping', {}))
        self.enterContext(patch.object(Node, '_mapping_cache_metadata', {}))
        for org in ('org', 'other', Organization.ROOT_ID):
            Node.set_node_all_asset_ids_mapping_to_memory(org, {'node': ['asset']})
        handlers['fm.node_asset_mapping']('org')
        self.assertEqual(set(Node.orgid_nodekey_assetsid_mapping), {'other'})
        self.assertEqual(set(Node._mapping_cache_metadata), {'other'})
        self.assertTrue(Organization.orgs_mapping)
        self.assertTrue(ConnectMethodUtil._all_methods)
        self.assertIsNot(vault_client._wrapped, empty)

        for invalidate in handlers.values():
            invalidate(None)
        self.assertFalse(Node.orgid_nodekey_assetsid_mapping)
        self.assertFalse(Node._mapping_cache_metadata)
        self.assertIsNone(Organization.orgs_mapping)
        self.assertFalse(ConnectMethodUtil._all_methods)
        self.assertIs(vault_client._wrapped, empty)


class BlackholeHandler(socketserver.StreamRequestHandler):
    def handle(self):
        while line := self.rfile.readline():
            args = []
            for _ in range(int(line[1:])):
                size = int(self.rfile.readline()[1:])
                args.append(self.rfile.read(size))
                self.rfile.read(2)
            command = args[0].upper()
            if command in (b'GET', b'INCR'):
                self.server.commands.append(command)
                if len(self.server.commands) == 1:
                    self.server.release.wait(2)
                    return
                self.wfile.write(b':2\r\n')
            elif command == b'PING':
                self.wfile.write(b'+PONG\r\n')
            else:
                self.wfile.write(b'+OK\r\n')


class RedisTimeoutTests(unittest.TestCase):
    def test_timeout_does_not_replay_commands_and_next_call_reconnects(self):
        for command in ('GET', 'INCR'):
            with self.subTest(command=command):
                server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), BlackholeHandler)
                server.commands = []
                server.release = threading.Event()
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                options = dict(settings.CACHES['default']['OPTIONS'])
                options.update(SOCKET_TIMEOUT=0.1, SOCKET_CONNECT_TIMEOUT=0.1)
                client = ConnectionFactory(options).connect(
                    f'redis://127.0.0.1:{server.server_address[1]}/0'
                )
                try:
                    started = time.monotonic()
                    with self.assertRaises(TimeoutError):
                        client.execute_command(command, 'blackhole-test')
                    self.assertLess(time.monotonic() - started, 1)
                    self.assertEqual(server.commands, [command.encode()])
                    self.assertEqual(client.execute_command(command, 'blackhole-test'), 2)
                    self.assertEqual(len(server.commands), 2)
                finally:
                    client.close()
                    client.connection_pool.disconnect()
                    server.release.set()
                    server.shutdown()
                    server.server_close()
                    thread.join(2)


@unittest.skipUnless(shutil.which('redis-server'), 'redis-server is required')
class RedisBlockingIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory(prefix='jms-redis-')
        cls.addClassCleanup(cls.tempdir.cleanup)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        cls.url = f'redis://127.0.0.1:{port}/0'
        cls.process = subprocess.Popen([
            shutil.which('redis-server'), '--bind', '127.0.0.1', '--port', str(port),
            '--save', '', '--appendonly', 'no', '--dir', cls.tempdir.name,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.addClassCleanup(cls.stop_server)
        cache_settings = deepcopy(settings.CACHES)
        for alias in ('default', 'blocking', 'pubsub'):
            cache_settings[alias]['LOCATION'] = cls.url
            cache_settings[alias]['OPTIONS']['SOCKET_CONNECT_TIMEOUT'] = 0.3
        cache_settings['default']['OPTIONS']['SOCKET_TIMEOUT'] = 0.3
        cls.cache_override = override_settings(CACHES=cache_settings)
        cls.cache_override.enable()
        cls.addClassCleanup(cls.cache_override.disable)
        cls.client = get_redis_client()
        cls.blocking_client = get_redis_client(cache_alias='blocking')
        cls.addClassCleanup(cls.client.connection_pool.disconnect)
        cls.addClassCleanup(cls.blocking_client.connection_pool.disconnect)
        for _ in range(100):
            try:
                cls.client.ping()
                break
            except ConnectionError:
                if cls.process.poll() is not None:
                    raise RuntimeError('Test Redis exited during startup')
                time.sleep(0.02)
        else:
            raise RuntimeError('Test Redis did not start')

    @classmethod
    def stop_server(cls):
        cls.process.terminate()
        cls.process.wait(timeout=5)

    def test_cache_and_blocking_connections_are_isolated(self):
        regular = self.client.connection_pool
        blocking = self.blocking_client.connection_pool
        self.assertIsNot(regular, blocking)
        self.assertEqual(regular.make_connection().socket_timeout, 0.3)
        self.assertIsNone(blocking.make_connection().socket_timeout)
        key = f'test:{uuid4()}'
        self.client.set(key, 'shared-database')
        try:
            self.assertEqual(self.blocking_client.get(key), b'shared-database')
        finally:
            self.client.delete(key)

    def test_lock_waits_past_cache_socket_timeout_for_release(self):
        name = f'test:{uuid4()}'
        owner = DistributedLock(name, expire=10)
        waiter = DistributedLock(name, expire=10)
        self.assertIs(owner._client.connection_pool, self.blocking_client.connection_pool)
        self.assertTrue(owner.acquire(blocking=False))
        timer = threading.Timer(0.7, owner.release)
        timer.start()
        started = time.monotonic()
        acquired = False
        try:
            acquired = waiter.acquire(timeout=2)
            self.assertTrue(acquired)
            self.assertGreaterEqual(time.monotonic() - started, 0.65)
        finally:
            timer.join(2)
            if acquired:
                waiter.release()
            if owner.get_owner_id() == owner.id:
                owner.release()

    def test_lock_acquire_still_honors_its_timeout(self):
        name = f'test:{uuid4()}'
        owner = DistributedLock(name, expire=10)
        waiter = DistributedLock(name, expire=10)
        self.assertTrue(owner.acquire(blocking=False))
        started = time.monotonic()
        try:
            self.assertFalse(waiter.acquire(timeout=1))
            self.assertGreaterEqual(time.monotonic() - started, 0.9)
        finally:
            owner.release()

    def test_idle_subscription_does_not_reconnect_and_receives_message(self):
        messages = Queue()
        completed = threading.Event()
        publisher = RedisPubSub(f'test:{uuid4()}')
        self.assertIs(publisher.redis.connection_pool, self.client.connection_pool)
        with patch.object(publisher, '_new_pubsub', wraps=publisher._new_pubsub) as new_pubsub:
            with patch('common.utils.connection.safe_db_connection', return_value=nullcontext()):
                subscription = publisher.subscribe(messages.put, complete=completed.set)
                try:
                    time.sleep(1.5)
                    publisher.publish({'test': 'idle'})
                    self.assertEqual(messages.get(timeout=2), {'test': 'idle'})
                    new_pubsub.assert_called_once_with()
                finally:
                    subscription.unsubscribe()
                    self.assertTrue(completed.wait(2))

    def test_subscribe_callback_precedes_live_events_after_each_connection(self) -> None:
        events: Queue[str] = Queue()
        completed = threading.Event()
        publisher = RedisPubSub(f'test:{uuid4()}')

        def snapshot() -> None:
            # Messages published during the initial read must already be queued.
            publisher.publish('live')
            events.put('snapshot')

        with patch('common.utils.connection.safe_db_connection', return_value=nullcontext()):
            subscription = publisher.subscribe(events.put, complete=completed.set, on_subscribe=snapshot)
            try:
                self.assertEqual(events.get(timeout=2), 'snapshot')
                self.assertEqual(events.get(timeout=2), 'live')
                rows = self.client.client_list()
                assert isinstance(rows, list)
                reader, = [row for row in rows if int(row['sub']) == 1]
                with patch('common.utils.connection.logger.error'):
                    self.assertEqual(self.client.client_kill_filter(_id=reader['id']), 1)
                    self.assertEqual(events.get(timeout=4), 'snapshot')
                    self.assertEqual(events.get(timeout=2), 'live')
            finally:
                subscription.unsubscribe()
                self.assertTrue(completed.wait(2))

    def test_shared_invalidations_recover_without_disturbing_other_subscriptions(self) -> None:
        events: Queue[tuple[str, object]] = Queue()
        channels = [f'test:{uuid4()}' for _ in range(4)]

        def record(channel: str, item: object) -> None:
            if item == 'fail':
                raise RuntimeError('failed invalidation')
            events.put((channel, item))

        def readers() -> dict[int, str]:
            rows = self.client.client_list()
            assert isinstance(rows, list)
            clients = [c for c in rows if int(c['sub'])]
            self.assertEqual(len(clients), 2)
            return {int(c['sub']): c['id'] for c in clients}

        def expect_refresh() -> None:
            self.assertCountEqual(
                [events.get(timeout=4) for _ in channels], [(channel, None) for channel in channels],
            )

        separate_channel = f'test:{uuid4()}'
        separate = self.enterContext(self.client.pubsub())
        separate.subscribe(separate_channel)
        self.assertEqual(separate.get_message(timeout=2), {
            'type': 'subscribe', 'pattern': None, 'channel': separate_channel.encode(), 'data': 1,
        })
        subscription = RedisPubSub.subscribe_invalidations({ch: partial(record, ch) for ch in channels})
        self.addCleanup(subscription.unsubscribe)
        expect_refresh()
        before = readers()
        self.assertEqual(set(before), {1, 4})

        with patch('common.utils.connection.logger.exception') as log:
            self.client.publish(channels[0], b'bad json')
            self.client.publish(channels[1], b'"fail"')
            self.client.publish(channels[2], b'"ok"')
            self.assertEqual(events.get(timeout=2), (channels[2], 'ok'))
            self.assertEqual(log.call_count, 2)
        self.assertEqual(readers(), before)

        # Drop only the shared socket on this test's dedicated Redis server.
        with patch('common.utils.connection.logger.error'):
            self.assertEqual(self.client.client_kill_filter(_id=before[4]), 1)
            expect_refresh()
        after = readers()
        self.assertNotEqual(after[4], before[4])
        self.assertEqual(after[1], before[1])
        self.client.publish(separate_channel, b'still live')
        self.assertEqual(separate.get_message(timeout=2), {
            'type': 'message', 'pattern': None, 'channel': separate_channel.encode(), 'data': b'still live',
        })
        for ch in channels:
            self.assertEqual(self.client.publish(ch, b'"live"'), 1)
            self.assertEqual(events.get(timeout=2), (ch, 'live'))
