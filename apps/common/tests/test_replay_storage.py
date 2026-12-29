import os
import shutil
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO
from unittest.mock import Mock, call, patch

from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError
from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from common.api.patch import AsyncApiMixin
from common.db.utils import close_idle_db_connections
from common.storage import base as storage_base
from common.storage.ftp_file import FTPFileStorageHandler
from common.storage.jms_storage import s3
from common.storage.replay import ReplayStorageHandler, SessionPartReplayStorageHandler
from terminal.api.session.session import SessionViewSet


class FakeStorage:
    def __init__(self, files=(), available=True, download_error=None, content=b'x'):
        self.files = set(files)
        self.available = available
        self.download_error = download_error
        self.content = content
        self.exists_calls = []
        self.download_calls = []

    def is_available(self):
        return self.available

    def exists(self, path):
        self.exists_calls.append(path)
        return self.available and path in self.files

    def download(self, src, target):
        self.download_calls.append((src, target))
        with open(target, 'wb') as f:
            f.write(self.content)
        # 出错时已经写入了部分内容, 模拟下载中途失败: 异常时抛出, 其他值作为错误返回
        if isinstance(self.download_error, Exception):
            raise self.download_error
        if self.download_error:
            return False, self.download_error
        return True, None


def build_fake_storage(config):
    # 测试用的存储配置里直接放存储对象, 放异常表示初始化失败
    storage = config['storage']
    if isinstance(storage, Exception):
        raise storage
    return storage


def fake_storages(*items, preferred=None):
    return storage_base.ObjectStorages({name: {'storage': storage} for name, storage in items}, preferred)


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
    path = '2026-11-30/x.cast.gz'

    def setUp(self):
        patcher = patch.object(storage_base.jms_storage, 'get_object_storage', side_effect=build_fake_storage)
        self.build = patcher.start()
        self.addCleanup(patcher.stop)

    def test_preferred_storage_first_and_db_released_before_storage_io(self):
        configs = {'a': {'TYPE': 's3'}, 'b': {'TYPE': 's3'}, 'c': {'TYPE': 's3'}}
        events = Mock()
        with patch.object(storage_base, 'get_replay_storage_configs', return_value=configs), \
                patch.object(storage_base, 'close_idle_db_connections', events.close), \
                patch.object(storage_base.jms_storage, 'get_object_storage', events.build):
            storages = storage_base.get_object_storages('b')
            # 只查配置, 还没有初始化任何存储
            self.assertEqual(events.mock_calls, [call.close()])
            self.assertEqual([name for name, _ in storages], ['b', 'a', 'c'])
        self.assertEqual(events.build.call_count, 3)

    def test_unknown_preferred_storage_keeps_order(self):
        storages = fake_storages(('a', FakeStorage()), ('b', FakeStorage()), preferred='default')
        self.assertEqual([name for name, _ in storages], ['a', 'b'])

    def test_storages_built_lazily_and_once(self):
        storages = fake_storages(('a', FakeStorage()), ('b', FakeStorage()), ('c', FakeStorage()))
        self.assertTrue(storages)
        self.build.assert_not_called()

        self.assertEqual(next(iter(storages))[0], 'a')
        self.assertEqual(self.build.call_count, 1)
        list(storages)
        list(storages)
        self.assertEqual(self.build.call_count, 3)
        self.assertFalse(fake_storages())

    def make_session(self):
        session = Mock(id=uuid.uuid4())
        session.find_ok_relative_path_in_storage.side_effect = lambda storage: next(
            (path for path in (self.path,) if storage.exists(path)), None
        )
        session.get_local_path_by_relative_path.side_effect = lambda path: 'replay/' + path
        return session

    def make_media_dir(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        media = SimpleNamespace(base_location=base, url=lambda path: '/media/' + path)
        patcher = patch.object(storage_base, 'default_storage', media)
        patcher.start()
        self.addCleanup(patcher.stop)
        return base

    def download(self, *items, preferred=None):
        handler = ReplayStorageHandler(self.make_session())
        self.media = self.make_media_dir()
        with patch.object(storage_base, 'get_object_storages',
                          side_effect=lambda name: fake_storages(*items, preferred=name)), \
                patch.object(handler, 'get_preferred_storage_name', return_value=preferred):
            return handler.download()

    def local_files(self):
        return sorted(
            os.path.relpath(os.path.join(root, name), self.media)
            for root, _, names in os.walk(self.media) for name in names
        )

    def test_other_storages_not_built_when_found_in_preferred(self):
        minio = FakeStorage(files={self.path})
        local_path, url = self.download(('ftp', RuntimeError('ftp unreachable')), ('nfs', FakeStorage()),
                                        ('minio', minio), preferred='minio')
        self.assertEqual(local_path, 'replay/' + self.path)
        self.assertEqual(len(minio.download_calls), 1)
        self.assertEqual(self.build.call_count, 1)

    def test_replay_downloaded_from_storage_where_found(self):
        down = FakeStorage(available=False)
        has_file = FakeStorage(files={self.path})
        local_path, url = self.download(('down', down), ('minio', has_file), preferred='down')

        self.assertEqual(local_path, 'replay/' + self.path)
        self.assertEqual(down.download_calls, [])
        self.assertEqual(len(has_file.download_calls), 1)
        # 找到后不再为下载重新探测
        self.assertEqual(has_file.exists_calls, [self.path])

    def test_broken_storage_does_not_block_download(self):
        has_file = FakeStorage(files={self.path})
        local_path, url = self.download(('broken', RuntimeError('init error')), ('minio', has_file),
                                        preferred='broken')
        self.assertEqual(local_path, 'replay/' + self.path)
        self.assertEqual(len(has_file.download_calls), 1)

    def test_download_error_falls_back_to_next_storage(self):
        failing = FakeStorage(files={self.path}, download_error=EOFError('connection lost'))
        backup = FakeStorage(files={self.path})
        local_path, url = self.download(('ftp', failing), ('minio', backup), preferred='ftp')
        self.assertEqual(local_path, 'replay/' + self.path)
        self.assertEqual(len(failing.download_calls), 1)
        self.assertEqual(len(backup.download_calls), 1)

    def test_failed_download_leaves_no_partial_file(self):
        # 下载中途失败时不留下不完整的文件, 否则之后会被当成已下载的录像返回
        failing = FakeStorage(files={self.path}, download_error=EOFError('connection lost'), content=b'half')
        local_path, msg = self.download(('ftp', failing))
        self.assertIsNone(local_path)
        self.assertIn('connection lost', msg)
        self.assertEqual(self.local_files(), [])

        timeout = FakeStorage(files={self.path}, download_error='read timeout', content=b'half')
        backup = FakeStorage(files={self.path}, content=b'full')
        local_path, url = self.download(('oss', timeout), ('minio', backup))
        self.assertEqual(local_path, 'replay/' + self.path)
        self.assertEqual(self.local_files(), [local_path])
        with open(os.path.join(self.media, local_path), 'rb') as f:
            self.assertEqual(f.read(), b'full')

    def test_not_found_message_lists_unavailable_storages(self):
        local_path, msg = self.download(('down', FakeStorage(available=False)),
                                        ('broken', RuntimeError('init error')), ('minio', FakeStorage()))
        self.assertIsNone(local_path)
        self.assertIn('unavailable storages: down, broken', msg)

    def test_unavailable_storage_recorded_when_used(self):
        # 不可用状态有过期时间: 后面的存储很慢时, 前面存储的不可用状态可能在遍历结束前就过期了
        down = FakeStorage(available=False)
        slow = FakeStorage()
        slow.exists = Mock(side_effect=lambda path: setattr(down, 'available', True))
        local_path, msg = self.download(('down', down), ('slow', slow), ('broken', RuntimeError('init error')),
                                        preferred='down')
        self.assertIsNone(local_path)
        self.assertIn('unavailable storages: down, broken', msg)

    def test_part_file_storages_built_lazily(self):
        session = Mock(id=uuid.uuid4())
        session.get_replay_part_file_local_storage_path.side_effect = lambda name: 'replay/parts/' + name
        session.get_replay_part_file_relative_path.side_effect = lambda name: 'parts/' + name
        minio = FakeStorage(files={'parts/0.part.mp4'})
        items = (('ftp', RuntimeError('ftp unreachable')), ('minio', minio))
        with tempfile.TemporaryDirectory() as base, \
                patch('common.storage.replay.default_storage',
                      SimpleNamespace(base_location=base, url=lambda path: '/media/' + path)), \
                patch('common.storage.replay.get_session_preferred_storage_name', return_value='minio'), \
                patch('common.storage.replay.get_object_storages',
                      side_effect=lambda name: fake_storages(*items, preferred=name)):
            handler = SessionPartReplayStorageHandler(session)
            local_path, url = handler.download_part_file('0.part.mp4')
            self.assertEqual(local_path, 'replay/parts/0.part.mp4')
            self.assertTrue(os.path.isfile(os.path.join(base, local_path)))
            # 在优先存储找到, 没有初始化其他存储
            self.assertEqual(self.build.call_count, 1)

            local_path, msg = handler.download_part_file('1.part.mp4')
            self.assertIsNone(local_path)
            self.assertIn('unavailable storages: ftp', msg)
            self.assertEqual(self.build.call_count, 2)

    def test_ftp_file_only_downloaded_from_storage_that_has_it(self):
        path = 'FTP_FILES/2026-11-30/file.txt'
        without_file = FakeStorage()
        broken = FakeStorage(files={path})
        broken.exists = Mock(side_effect=EOFError())
        has_file = FakeStorage(files={path})
        handler = FTPFileStorageHandler(SimpleNamespace(filepath=path))
        items = (('oss', without_file), ('broken', broken), ('server', has_file))
        self.make_media_dir()
        with patch.object(storage_base, 'get_object_storages',
                          side_effect=lambda name: fake_storages(*items, preferred=name)):
            local_path, url = handler.download()
            self.assertEqual(local_path, path)
            # 没有该文件的存储不会被调用下载, 不会在本地留下空文件
            self.assertEqual(without_file.download_calls, [])
            self.assertEqual(broken.download_calls, [])
            self.assertEqual(len(has_file.download_calls), 1)

            items = (('oss', without_file),)
            local_path, msg = handler.download()
            self.assertIsNone(local_path)
            self.assertEqual(msg, 'Not found FTP file')
            self.assertEqual(without_file.download_calls, [])

    def test_part_file_storages_built_once(self):
        session = SimpleNamespace(id=uuid.uuid4(), terminal=None)
        handler = SessionPartReplayStorageHandler(session)
        with patch('common.storage.replay.get_object_storages', return_value=fake_storages()) as get_storages:
            handler.get_storages()
            handler.get_storages()
        get_storages.assert_called_once_with(None)


LOCMEM_CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                             'LOCATION': 'replay-storage-tests'}}


class ReplayUpdateStorageTests(SimpleTestCase):
    def test_azure_replaces_the_exact_blob_with_file_contents(self) -> None:
        from common.storage.jms_storage.azure import AzureStorage

        storage = AzureStorage({})
        client = Mock()
        storage.client = client
        client.get_blob_client.return_value.exists.return_value = False
        self.assertFalse(storage.exists_strict('session.sig'))
        client.get_blob_client.assert_called_once_with('session.sig')
        uploads = {}

        def upload(name: str, source: BinaryIO, overwrite: bool) -> None:
            self.assertTrue(overwrite)
            uploads[name] = source.read()

        client.upload_blob.side_effect = upload
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, 'previous.sig')
            source.write_bytes(b'signature')
            self.assertEqual(storage.upload(str(source), 'session.sig'), (True, None))
        self.assertEqual(uploads, {'session.sig': b'signature'})

    def test_sftp_reads_and_checks_the_same_path_as_upload(self) -> None:
        from common.storage.jms_storage.sftp import SFTPStorage

        storage = object.__new__(SFTPStorage)
        storage.sftp_root_path = '/replays'
        client = Mock()
        storage.sftp = client
        client.stat.return_value.st_mode = None
        self.assertTrue(storage.exists_strict('day/session.sig'))
        client.stat.assert_called_once_with('/replays/day/session.sig')
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, 'previous.sig')
            self.assertEqual(storage.download('day/session.sig', target), (True, None))
            client.get.assert_called_once_with('/replays/day/session.sig', target)
        client.stat.side_effect = [FileNotFoundError, PermissionError]
        self.assertFalse(storage.exists_strict('day/session.sig'))
        with self.assertRaises(PermissionError):
            storage.exists_strict('day/session.sig')

    def test_metadata_probes_distinguish_absence_from_storage_errors(self) -> None:
        from common.storage.jms_storage.ftp import FTPStorage
        from common.storage.jms_storage.obs import OBSStorage
        from common.storage.jms_storage.oss import OSSStorage

        ftp = object.__new__(FTPStorage)
        ftp.client = Mock()
        ftp.client.nlst.side_effect = [['day/session.sig.bak'], PermissionError]
        obs = OBSStorage({})
        obs.obsClient = Mock()
        obs.obsClient.getObjectMetadata.side_effect = [SimpleNamespace(status=404), SimpleNamespace(status=503)]
        oss = OSSStorage({})
        oss.client = Mock()
        oss.client.object_exists.side_effect = [False, TimeoutError]
        for storage in (ftp, obs, oss):
            with self.subTest(storage=type(storage).__name__):
                self.assertFalse(storage.exists_strict('day/session.sig'))
                with self.assertRaises(OSError):
                    storage.exists_strict('day/session.sig')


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
