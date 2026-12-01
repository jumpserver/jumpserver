import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from threading import Event, Thread, current_thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from redis.exceptions import ConnectionError

from common.api.patch import AsyncApiMixin


@unittest.skipUnless(shutil.which('redis-server'), 'redis-server is required')
class AsyncApiDuplicateTaskTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tempdir = tempfile.TemporaryDirectory(prefix='jms-async-api-')
        cls.addClassCleanup(cls.tempdir.cleanup)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        cls.process = subprocess.Popen([
            shutil.which('redis-server'), '--bind', '127.0.0.1', '--port', str(port),
            '--save', '', '--appendonly', 'no', '--dir', cls.tempdir.name,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.addClassCleanup(cls.stop_redis)
        cache_settings = override_settings(CACHES={'default': {
            'BACKEND': 'redis_lock.django_cache.RedisCache',
            'LOCATION': f'redis://127.0.0.1:{port}/0',
            'KEY_PREFIX': 'async-api-tests',
        }})
        cache_settings.enable()
        cls.addClassCleanup(cache_settings.disable)
        client = cache.client.get_client(write=True)
        cls.addClassCleanup(client.connection_pool.disconnect)
        for _ in range(100):
            try:
                client.ping()
                break
            except ConnectionError:
                if cls.process.poll() is not None:
                    raise RuntimeError('Test Redis exited during startup')
                time.sleep(0.02)
        else:
            raise RuntimeError('Test Redis did not start')

    @classmethod
    def stop_redis(cls):
        cls.process.terminate()
        cls.process.wait(timeout=5)

    def setUp(self):
        cache.clear()

    @staticmethod
    def make_view(key='async-test-key', refresh=False):
        view = AsyncApiMixin()
        view.async_cache_key = key
        view.request = SimpleNamespace(GET={'refresh': '1'} if refresh else {})
        return view

    def test_concurrent_requests_start_one_task(self):
        # 两个请求都在对方写入缓存之前检查了缓存
        with patch('common.api.patch.Thread') as thread, \
                patch.object(AsyncApiMixin, 'get_cache_data', return_value=None):
            first = self.make_view().do_async(Mock())
            second = self.make_view().do_async(Mock())
        self.assertEqual(thread.call_count, 1)
        self.assertEqual(first.data['status'], 'running')
        self.assertEqual(second.data['status'], 'running')

    def test_running_task_is_not_started_again(self):
        with patch('common.api.patch.Thread') as thread:
            self.make_view().do_async(Mock())
            resp = self.make_view().do_async(Mock())
        self.assertEqual(thread.call_count, 1)
        self.assertEqual(resp.data['status'], 'running')

    def test_refresh_while_running_reuses_task(self):
        started, release = Event(), Event()
        handler = Mock(side_effect=lambda: (started.set(), release.wait(5),
                                            SimpleNamespace(data={'run': 1}, status_code=200))[-1])
        first = self.make_view()
        first.do_async(handler)
        self.assertTrue(started.wait(5))

        # 任务运行中带 refresh 请求: 不删除运行状态, 不启动第二个任务
        resp = self.make_view(refresh=True).do_async(handler)
        self.assertEqual(resp.data['status'], 'running')
        self.assertEqual(cache.get(first.async_cache_key)['status'], 'running')

        release.set()
        for _ in range(100):
            if cache.get(first.async_cache_key)['status'] != 'running':
                break
            Event().wait(0.05)
        self.assertEqual(handler.call_count, 1)
        self.assertEqual(cache.get(first.async_cache_key)['resp']['data'], {'run': 1})

    def test_concurrent_refresh_starts_one_task(self):
        # 刷新请求 A 读到旧的 ok 结果后暂停, 刷新请求 B 在这期间完整执行, 然后 A 继续
        key = 'async-test-key'
        cache.set(key, {'status': 'ok', 'resp': {'data': {}, 'status': 200}}, 600)
        a_read, b_done = Event(), Event()
        spy = Mock(wraps=cache)

        def get(k, *args, **kwargs):
            value = cache.get(k, *args, **kwargs)
            if k == key and current_thread().name == 'refresh-a' and not a_read.is_set():
                a_read.set()
                b_done.wait(5)
            return value

        spy.get.side_effect = get
        responses = {}
        with patch('common.api.patch.cache', spy), patch('common.api.patch.Thread') as thread:
            a = Thread(name='refresh-a', target=lambda: responses.update(
                a=self.make_view(key, refresh=True).do_async(Mock())))
            a.start()
            self.assertTrue(a_read.wait(5))
            responses['b'] = self.make_view(key, refresh=True).do_async(Mock())
            b_done.set()
            a.join(5)

        self.assertEqual(thread.call_count, 1)
        self.assertEqual(responses['a'].data['status'], 'running')
        self.assertEqual(responses['b'].data['status'], 'running')
        self.assertEqual(cache.get(key)['status'], 'running')

    def test_refresh_after_finish_runs_again(self):
        for status in ('ok', 'error'):
            cache.set('async-test-key', {'status': status, 'resp': {'data': {}, 'status': 200}}, 600)
            with patch('common.api.patch.Thread') as thread:
                resp = self.make_view(refresh=True).do_async(Mock())
            self.assertEqual(thread.call_count, 1, status)
            self.assertEqual(resp.data['status'], 'running')
            self.assertEqual(cache.get('async-test-key')['status'], 'running')

    def run_task(self, handler, **attrs):
        """Claim and run a task, returning (view, update spy, worker)."""
        view = self.make_view()
        view.async_cache_keepalive_interval = 0.05
        for name, value in attrs.items():
            setattr(view, name, value)
        self.assertTrue(view.claim_async_task())
        spy = Mock(wraps=view.update_async_task)
        patcher = patch.object(view, 'update_async_task', spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        worker = Thread(target=view.do_in_thread_with_keepalive, args=(handler,))
        worker.start()
        return view, spy, worker

    def test_state_kept_alive_while_task_runs(self):
        started, release = Event(), Event()

        def handler():
            started.set()
            release.wait(5)
            return SimpleNamespace(data={'ok': 1}, status_code=200)

        view, spy, worker = self.run_task(handler)
        started.wait(5)
        Event().wait(0.3)
        touched_while_running = spy.call_count
        release.set()
        worker.join(5)
        calls_after_finish = spy.call_count
        Event().wait(0.2)

        self.assertGreater(touched_while_running, 1)
        spy.assert_any_call(view.initial_data)
        # 任务结束后不再续期
        self.assertLessEqual(spy.call_count - calls_after_finish, 1)
        self.assertEqual(cache.get(view.async_cache_key)['status'], 'ok')

    def test_keepalive_stops_when_task_fails(self):
        def handler():
            Event().wait(0.3)
            raise RuntimeError('boom')

        view, spy, worker = self.run_task(handler)
        worker.join(5)
        count = spy.call_count
        Event().wait(0.2)

        self.assertGreater(count, 1)
        self.assertLessEqual(spy.call_count - count, 1)
        self.assertEqual(cache.get(view.async_cache_key)['status'], 'error')

    def test_keepalive_stops_after_max_duration(self):
        # 任务卡住超过续期上限后不再续期, 状态过期后可以重新执行
        release = Event()
        view, spy, worker = self.run_task(release.wait, async_cache_keepalive_max=0.2)
        self.addCleanup(worker.join, 5)
        self.addCleanup(release.set)
        Event().wait(0.5)
        count = spy.call_count
        Event().wait(0.3)

        self.assertGreater(count, 1)
        self.assertEqual(spy.call_count, count)
        self.assertEqual(cache.get(view.async_cache_key)['status'], 'running')

    def test_expired_task_cannot_overwrite_retry_result(self):
        for outcome in ('ok', 'error'):
            with self.subTest(old_task_outcome=outcome):
                cache.clear()
                started, release = Event(), Event()

                def old_handler():
                    started.set()
                    release.wait(5)
                    if outcome == 'error':
                        raise RuntimeError('old download failed')
                    return SimpleNamespace(data={'run': 'old'}, status_code=200)

                old = self.make_view()
                old.async_cache_timeout = 0.15
                old.async_cache_keepalive_interval = 0.02
                old.async_cache_keepalive_max = 0.1
                self.assertTrue(old.claim_async_task())
                worker = Thread(target=old.do_in_thread_with_keepalive, args=(old_handler,))
                worker.start()
                try:
                    self.assertTrue(started.wait(5))
                    deadline = time.monotonic() + 3
                    while cache.get(old.async_cache_key) is not None and time.monotonic() < deadline:
                        Event().wait(0.02)
                    self.assertIsNone(cache.get(old.async_cache_key))

                    retry = self.make_view()
                    self.assertTrue(retry.claim_async_task())
                    retry.do_in_thread(lambda: SimpleNamespace(data={'run': 'retry'}, status_code=200))
                    expected = cache.get(retry.async_cache_key)
                    self.assertEqual(expected['status'], 'ok')
                    self.assertEqual(expected['resp']['data'], {'run': 'retry'})
                    release.set()
                    worker.join(5)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(cache.get(retry.async_cache_key), expected)
                finally:
                    release.set()
                    worker.join(5)

    def test_old_keepalive_cannot_extend_new_task(self):
        old = self.make_view()
        self.assertTrue(old.claim_async_task())
        cache.delete(old.async_cache_key)
        retry = self.make_view()
        retry.async_cache_timeout = 0.15
        self.assertTrue(retry.claim_async_task())
        done = Mock()
        done.wait.side_effect = (False, True)
        old._keep_async_cache_alive(done)

        # An old heartbeat must not renew the new task using the old 600s TTL.
        client = cache.client
        ttl = client.get_client(write=True).pttl(client.make_key(retry.async_cache_key))
        self.assertGreater(ttl, 0)
        self.assertLessEqual(ttl, 150)
        self.assertEqual(cache.get(retry.async_cache_key), retry.initial_data)

    def test_worker_that_lost_its_claim_does_not_start(self):
        old = self.make_view()
        self.assertTrue(old.claim_async_task())
        cache.delete(old.async_cache_key)
        retry = self.make_view()
        self.assertTrue(retry.claim_async_task())
        handler = Mock(return_value=SimpleNamespace(data={'run': 'old'}, status_code=200))

        old.do_in_thread(handler)

        handler.assert_not_called()
        self.assertEqual(cache.get(retry.async_cache_key), retry.initial_data)
