import uuid
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError
from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from common.api.patch import AsyncApiMixin
from common.db.utils import close_idle_db_connections
from common.storage import base as storage_base
from common.storage.jms_storage import s3
from common.storage.replay import ReplayStorageHandler, SessionPartReplayStorageHandler
from terminal.api.session.session import SessionViewSet


class FakeStorage:
    def __init__(self, files=(), available=True):
        self.files = set(files)
        self.available = available
        self.exists_calls = []
        self.download_calls = []

    def is_available(self):
        return self.available

    def exists(self, path):
        self.exists_calls.append(path)
        return self.available and path in self.files

    def download(self, src, target):
        self.download_calls.append((src, target))
        return True, None


class DownloadRouteTransactionTests(SimpleTestCase):
    def test_only_download_route_skips_request_transaction(self):
        download = SessionViewSet.as_view({'get': 'download'})
        self.assertEqual(getattr(download, '_non_atomic_requests', set()), {'default'})

        for actions in ({'get': 'list'}, {'get': 'retrieve', 'put': 'update'}):
            view = SessionViewSet.as_view(actions)
            self.assertFalse(getattr(view, '_non_atomic_requests', set()), actions)


class DbConnectionReleaseTests(SimpleTestCase):
    @staticmethod
    def make_conn(connected=True, in_atomic_block=False, autocommit=True):
        return Mock(connection=object() if connected else None,
                    in_atomic_block=in_atomic_block, autocommit=autocommit)

    def test_close_idle_db_connections_only_closes_idle(self):
        idle = self.make_conn()
        closed = self.make_conn(connected=False)
        in_atomic = self.make_conn(in_atomic_block=True)
        manual_commit = self.make_conn(autocommit=False)
        with patch('common.db.utils.connections') as connections:
            connections.all.return_value = [idle, closed, in_atomic, manual_commit]
            close_idle_db_connections()
        idle.close.assert_called_once_with()
        for conn in (closed, in_atomic, manual_commit):
            conn.close.assert_not_called()

    def test_async_api_thread_closes_connections(self):
        view = AsyncApiMixin()
        view.async_cache_key = 'test-async-key'
        view.initial_data = {'status': 'running'}
        ok_handler = Mock(return_value=SimpleNamespace(data={}, status_code=200))
        bad_handler = Mock(side_effect=RuntimeError('boom'))

        for handler in (ok_handler, bad_handler):
            with patch('common.api.patch.connections') as connections, \
                    patch('common.api.patch.cache'):
                view.do_in_thread(handler)
            connections.close_all.assert_called_once_with()


class ObjectStorageLookupTests(SimpleTestCase):
    def test_preferred_storage_first_and_db_released_before_storage_io(self):
        configs = {'a': {'TYPE': 's3'}, 'b': {'TYPE': 's3'}, 'c': {'TYPE': 's3'}}
        events = Mock()
        with patch.object(storage_base, 'get_replay_storage_configs', return_value=configs), \
                patch.object(storage_base, 'close_idle_db_connections', events.close), \
                patch.object(storage_base.jms_storage, 'get_object_storage', events.build):
            storages = storage_base.get_object_storages('b')

        self.assertEqual([name for name, _ in storages], ['b', 'a', 'c'])
        self.assertEqual(events.mock_calls[0], call.close())
        self.assertEqual(events.build.call_count, 3)

    def test_unknown_preferred_storage_keeps_order(self):
        configs = {'a': {}, 'b': {}}
        with patch.object(storage_base, 'get_replay_storage_configs', return_value=configs), \
                patch.object(storage_base, 'close_idle_db_connections'), \
                patch.object(storage_base.jms_storage, 'get_object_storage'):
            storages = storage_base.get_object_storages('default')
        self.assertEqual([name for name, _ in storages], ['a', 'b'])

    def make_session(self):
        session = Mock(id=uuid.uuid4())
        session.find_ok_relative_path_in_storage.side_effect = lambda storage: next(
            (path for path in ('2026-11-30/x.cast.gz',) if storage.exists(path)), None
        )
        session.get_local_path_by_relative_path.side_effect = lambda path: 'replay/' + path
        return session

    def test_replay_downloaded_from_storage_where_found(self):
        down = FakeStorage(available=False)
        has_file = FakeStorage(files={'2026-11-30/x.cast.gz'})
        handler = ReplayStorageHandler(self.make_session())
        with patch.object(storage_base, 'get_object_storages',
                          return_value=[('down', down), ('minio', has_file)]), \
                patch.object(handler, 'get_preferred_storage_name', return_value='down'), \
                patch.object(storage_base, 'make_dirs'), \
                patch.object(storage_base.os.path, 'isdir', return_value=True):
            local_path, url = handler.download()

        self.assertEqual(local_path, 'replay/2026-11-30/x.cast.gz')
        self.assertEqual(down.download_calls, [])
        self.assertEqual(len(has_file.download_calls), 1)
        # 找到后不再为下载重新探测
        self.assertEqual(has_file.exists_calls, ['2026-11-30/x.cast.gz'])

    def test_not_found_message_lists_unavailable_storages(self):
        handler = ReplayStorageHandler(self.make_session())
        with patch.object(storage_base, 'get_object_storages',
                          return_value=[('down', FakeStorage(available=False)), ('minio', FakeStorage())]), \
                patch.object(handler, 'get_preferred_storage_name', return_value=None):
            local_path, msg = handler.download()
        self.assertIsNone(local_path)
        self.assertIn('unavailable storages: down', msg)

    def test_part_file_storages_built_once(self):
        session = SimpleNamespace(id=uuid.uuid4(), terminal=None)
        handler = SessionPartReplayStorageHandler(session)
        with patch('common.storage.replay.get_object_storages', return_value=[]) as get_storages:
            handler.get_storages()
            handler.get_storages()
        get_storages.assert_called_once_with(None)


LOCMEM_CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                             'LOCATION': 'replay-storage-tests'}}


@override_settings(CACHES=LOCMEM_CACHES)
class S3StorageAvailabilityTests(SimpleTestCase):
    config = {'TYPE': 's3', 'BUCKET': 'replay', 'ENDPOINT': 'http://10.255.255.1:9000',
              'ACCESS_KEY': 'ak', 'SECRET_KEY': 'sk', 'REGION': 'us-east-1'}

    def setUp(self):
        cache.clear()

    def make_storage(self, **client_errors):
        storage = s3.S3Storage(self.config)
        storage.client = Mock()
        for method, error in client_errors.items():
            getattr(storage.client, method).side_effect = error
        return storage

    def test_client_uses_configured_timeouts(self):
        storage = s3.S3Storage(self.config)
        config = storage.client.meta.config
        self.assertEqual(config.connect_timeout, settings.OBJECT_STORAGE_CONNECT_TIMEOUT)
        self.assertEqual(config.read_timeout, settings.OBJECT_STORAGE_READ_TIMEOUT)
        self.assertEqual(config.retries['total_max_attempts'], settings.OBJECT_STORAGE_MAX_ATTEMPTS)

    def test_unreachable_storage_is_skipped(self):
        storage = self.make_storage(head_object=ConnectTimeoutError(endpoint_url=self.config['ENDPOINT']))

        self.assertFalse(storage.exists('a'))
        self.assertFalse(storage.is_available())
        self.assertFalse(storage.exists('b'))
        ok, err = storage.download('a', '/tmp/a')
        self.assertFalse(ok)
        self.assertEqual(storage.client.head_object.call_count, 1)
        storage.client.download_file.assert_not_called()

        # 同一节点上的其他 worker / 新实例共享状态, 其他节点不受影响
        self.assertFalse(s3.S3Storage(self.config).is_available())
        with patch.object(s3.socket, 'gethostname', return_value='core-in-other-dc'):
            self.assertTrue(s3.S3Storage(self.config).is_available())

    def test_unavailable_state_expires_after_ttl(self):
        storage = self.make_storage(head_object=ConnectTimeoutError(endpoint_url=self.config['ENDPOINT']))
        with patch.object(s3.cache, 'set') as cache_set:
            storage.exists('a')
        cache_set.assert_called_once_with(storage._availability_key, 1, settings.OBJECT_STORAGE_UNAVAILABLE_TTL)

    @override_settings(OBJECT_STORAGE_UNAVAILABLE_TTL=0)
    def test_zero_ttl_disables_skipping(self):
        storage = self.make_storage(head_object=ConnectTimeoutError(endpoint_url=self.config['ENDPOINT']))
        self.assertFalse(storage.exists('a'))
        self.assertTrue(storage.is_available())

    def test_cache_error_does_not_block_storage(self):
        storage = self.make_storage()
        with patch.object(s3.cache, 'get', side_effect=RuntimeError('redis down')):
            self.assertTrue(storage.is_available())
            self.assertTrue(storage.exists('a'))

    def test_missing_object_does_not_mark_unavailable(self):
        storage = self.make_storage(head_object=ClientError(
            {'Error': {'Code': '404', 'Message': 'Not Found'}}, 'HeadObject'
        ))
        self.assertFalse(storage.exists('a'))
        self.assertTrue(storage.is_available())

    def test_download_connection_error_marks_unavailable(self):
        storage = self.make_storage(download_file=EndpointConnectionError(endpoint_url=self.config['ENDPOINT']))
        with patch.object(s3.os, 'makedirs'):
            ok, err = storage.download('a', '/tmp/x/a')
        self.assertFalse(ok)
        self.assertFalse(storage.is_available())
