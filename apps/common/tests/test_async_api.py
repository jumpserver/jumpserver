import uuid
from threading import Barrier, Event, Thread, current_thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.cache import cache, caches
from django.test import SimpleTestCase, override_settings
from django_redis.cache import RedisCache

from common.api.async_state import (
    LocalAsyncTaskState, RedisAsyncTaskState, get_async_task_state, get_owner_key
)
from common.api.patch import AsyncApiMixin

LOCMEM_CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                             'LOCATION': 'async-api-tests'}}


@override_settings(CACHES=LOCMEM_CACHES)
class AsyncApiDuplicateTaskTests(SimpleTestCase):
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
        # 刷新请求 A 占位时读到旧的 ok 结果后暂停, 这时刷新请求 B 也来占位:
        # 检查和写入是一个原子操作, B 一直等到 A 占位完成, 然后复用 A 的任务
        key = 'async-test-key'
        cache.set(key, {'status': 'ok', 'resp': {'data': {}, 'status': 200}}, 600)
        a_read, release = Event(), Event()
        spy = Mock(wraps=cache)

        def get(k, *args, **kwargs):
            value = cache.get(k, *args, **kwargs)
            if k == key and current_thread().name == 'refresh-a' and not a_read.is_set():
                a_read.set()
                release.wait(5)
            return value

        spy.get.side_effect = get
        responses = {}

        def refresh(name):
            responses[name] = self.make_view(key, refresh=True).do_async(Mock())

        with patch('common.api.async_state.cache', spy), patch('common.api.patch.Thread') as thread:
            a = Thread(name='refresh-a', target=refresh, args=('a',))
            b = Thread(name='refresh-b', target=refresh, args=('b',))
            a.start()
            self.assertTrue(a_read.wait(5))
            b.start()
            b.join(0.3)
            b_waited = b.is_alive()
            release.set()
            a.join(5)
            b.join(5)

        self.assertTrue(b_waited)
        self.assertEqual(thread.call_count, 1)
        self.assertEqual(responses['a'].data['status'], 'running')
        self.assertEqual(responses['b'].data['status'], 'running')
        self.assertEqual(cache.get(key)['status'], 'running')

    def test_refresh_after_finish_runs_again(self):
        for status in ('ok', 'error'):
            cache.clear()
            finished = self.make_view()
            self.assertEqual(finished.claim_async_task(), (None, True))
            self.assertTrue(finished.set_async_result(
                dict(finished.initial_data, status=status, resp={'data': {}, 'status': 200})))
            with patch('common.api.patch.Thread') as thread:
                resp = self.make_view(refresh=True).do_async(Mock())
            self.assertEqual(thread.call_count, 1, status)
            self.assertEqual(resp.data['status'], 'running')
            self.assertEqual(cache.get('async-test-key')['status'], 'running')

    def run_task(self, handler, **attrs):
        """在后台线程运行任务, 返回 (view, cache 的 spy, 任务线程)。
        Django 的 cache 对象是线程本地的, 续期发生在单独的线程里, 所以包住整个 cache 计数"""
        view = self.make_view()
        view.async_cache_keepalive_interval = 0.05
        for name, value in attrs.items():
            setattr(view, name, value)
        self.assertEqual(view.claim_async_task(), (None, True))
        spy = Mock(wraps=cache)
        patcher = patch('common.api.async_state.cache', spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        worker = Thread(target=view.do_in_thread_with_keepalive, args=(handler,))
        worker.start()
        return view, spy, worker

    @staticmethod
    def touches(spy, key):
        # 给任务状态续期的次数
        return sum(1 for call in spy.touch.call_args_list if call.args[0] == key)

    def test_state_kept_alive_while_task_runs(self):
        started, release = Event(), Event()

        def handler():
            started.set()
            release.wait(5)
            return SimpleNamespace(data={'ok': 1}, status_code=200)

        view, spy, worker = self.run_task(handler)
        started.wait(5)
        Event().wait(0.3)
        key = view.async_cache_key
        touched_while_running = self.touches(spy, key)
        release.set()
        worker.join(5)
        calls_after_finish = self.touches(spy, key)
        Event().wait(0.2)

        self.assertGreater(touched_while_running, 0)
        spy.touch.assert_any_call(key, view.async_cache_timeout)
        # 任务结束后不再续期
        self.assertLessEqual(self.touches(spy, key) - calls_after_finish, 1)
        self.assertEqual(cache.get(view.async_cache_key)['status'], 'ok')

    def test_keepalive_stops_when_task_fails(self):
        def handler():
            Event().wait(0.3)
            raise RuntimeError('boom')

        view, spy, worker = self.run_task(handler)
        worker.join(5)
        count = self.touches(spy, view.async_cache_key)
        Event().wait(0.2)

        self.assertGreater(count, 0)
        self.assertLessEqual(self.touches(spy, view.async_cache_key) - count, 1)
        self.assertEqual(cache.get(view.async_cache_key)['status'], 'error')

    def test_keepalive_stops_after_max_duration(self):
        # 任务卡住超过续期上限后不再续期, 状态过期后可以重新执行
        release = Event()
        view, spy, worker = self.run_task(release.wait, async_cache_keepalive_max=0.2)
        self.addCleanup(worker.join, 5)
        self.addCleanup(release.set)
        Event().wait(0.5)
        count = self.touches(spy, view.async_cache_key)
        Event().wait(0.3)

        self.assertGreater(count, 0)
        self.assertEqual(self.touches(spy, view.async_cache_key), count)
        self.assertEqual(cache.get(view.async_cache_key)['status'], 'running')

    def wait_for_status(self, key, status):
        for _ in range(100):
            if (cache.get(key) or {}).get('status') == status:
                return
            Event().wait(0.05)
        self.fail('status {} not reached'.format(status))

    def test_expired_task_does_not_overwrite_newer_result(self):
        # 旧任务卡住, 状态过期后新的请求重新执行并成功; 旧任务之后不管成功还是失败,
        # 都不能写入结果: 新结果还在时不覆盖, 新结果也过期了也不能重新写入旧结果
        for old_fails in (False, True):
            for expired in ('none', 'state', 'state_and_owner'):
                cache.clear()
                release = Event()

                def old_handler():
                    release.wait(5)
                    if old_fails:
                        raise RuntimeError('old task failed')
                    return SimpleNamespace(data={'run': 'old'}, status_code=200)

                threads = []

                def start_thread(*args, **kwargs):
                    thread = Thread(*args, **kwargs)
                    threads.append(thread)
                    return thread

                with patch('common.api.patch.Thread', side_effect=start_thread):
                    old = self.make_view()
                    old.do_async(old_handler)
                    key = old.async_cache_key
                    # 旧任务的状态过期 (超过续期上限后不再续期)
                    cache.delete(key)
                    new = self.make_view()
                    new.do_async(lambda: SimpleNamespace(data={'run': 'new'}, status_code=200))
                    self.wait_for_status(key, 'ok')
                    if expired != 'none':
                        cache.delete(key)
                    if expired == 'state_and_owner':
                        cache.delete(get_owner_key(key))
                    release.set()
                    for thread in threads:
                        thread.join(5)
                case = (old_fails, expired)
                data = cache.get(key)
                if expired == 'none':
                    self.assertEqual(data['status'], 'ok', case)
                    self.assertEqual(data['resp']['data'], {'run': 'new'}, case)
                else:
                    self.assertIsNone(data, case)

    def test_keepalive_stops_when_state_taken_over(self):
        # 状态过期后已经属于新的执行: 旧任务不再续期, 也不写结果
        release = Event()
        view, spy, worker = self.run_task(release.wait)
        self.addCleanup(worker.join, 5)
        self.addCleanup(release.set)
        key = view.async_cache_key
        cache.delete(key)
        newer = self.make_view()
        self.assertEqual(newer.claim_async_task(), (None, True))
        count = self.touches(spy, key)
        self.assertFalse(view.renew_async_task())
        Event().wait(0.3)
        release.set()
        worker.join(5)

        self.assertEqual(self.touches(spy, key), count)
        self.assertEqual(cache.get(key), newer.initial_data)

    def test_result_saved_when_state_expired_without_new_task(self):
        # 状态过期后还没有新的执行: 照常写入结果, 客户端能拿到
        release = Event()
        view, spy, worker = self.run_task(
            lambda: (release.wait(5), SimpleNamespace(data={'ok': 1}, status_code=200))[-1])
        cache.delete(view.async_cache_key)
        release.set()
        worker.join(5)

        data = cache.get(view.async_cache_key)
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['resp']['data'], {'ok': 1})


class AsyncTaskStateTests:
    """占位、续期、写结果, 本地缓存和 Redis 各跑一遍; 状态用真实的过期时间"""
    timeout = 1
    owner_timeout = 60

    def make_state(self):
        raise NotImplementedError

    def setUp(self):
        self.state = self.make_state()
        self.key = 'async-state-test-{}'.format(uuid.uuid4().hex)
        self.addCleanup(self.clear)

    def clear(self):
        cache.delete_many([self.key, get_owner_key(self.key)])

    @staticmethod
    def task(name):
        return {'status': 'running', 'task_id': '{}-{}'.format(name, uuid.uuid4().hex)}

    def claim(self, data, refresh=False, timeout=None):
        return self.state.claim(self.key, data, timeout or self.timeout, self.owner_timeout, refresh)

    def renew(self, data):
        return self.state.renew(self.key, data['task_id'], self.timeout, self.owner_timeout)

    def publish(self, data, result, timeout=None):
        data = dict(data, status='ok', result=result)
        return self.state.publish(self.key, data['task_id'], data, timeout or self.timeout, self.owner_timeout)

    def wait_expired(self):
        for _ in range(60):
            if cache.get(self.key) is None:
                return
            Event().wait(0.05)
        self.fail('state not expired')

    def test_concurrent_claims_start_one_task(self):
        for refresh in (False, True):
            for _ in range(20):
                self.clear()
                if refresh:
                    finished = self.task('finished')
                    self.claim(finished, timeout=60)
                    self.publish(finished, 'finished', timeout=60)
                barrier = Barrier(16)
                claimed = []

                def worker():
                    data = self.task('worker')
                    barrier.wait(5)
                    claimed.append(self.claim(data, refresh, timeout=60)[1])

                threads = [Thread(target=worker) for _ in range(16)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(5)
                self.assertEqual(len(claimed), 16, refresh)
                self.assertEqual(claimed.count(True), 1, refresh)

    def test_refresh_reuses_running_task_and_restarts_finished(self):
        a = self.task('a')
        self.assertEqual(self.claim(a, timeout=60), (None, True))
        state, claimed = self.claim(self.task('b'), refresh=True, timeout=60)
        self.assertFalse(claimed)
        self.assertEqual(state['task_id'], a['task_id'])

        self.assertTrue(self.publish(a, 'a', timeout=60))
        state, claimed = self.claim(self.task('c'), timeout=60)
        self.assertFalse(claimed)
        self.assertEqual(state['result'], 'a')
        self.assertTrue(self.claim(self.task('d'), refresh=True, timeout=60)[1])

    def test_only_owner_renews_and_writes(self):
        a, b = self.task('a'), self.task('b')
        self.assertTrue(self.claim(a)[1])
        self.assertFalse(self.renew(b))
        self.assertFalse(self.publish(b, 'b'))
        self.assertTrue(self.renew(a))
        self.assertEqual(cache.get(self.key)['task_id'], a['task_id'])

    def test_taken_over_task_cannot_write_after_newer_result_expired(self):
        # A 的状态过期 -> B 接替并完成 -> B 的结果也过期 -> A 完成: A 不能续期, 也不能写入
        a, b = self.task('a'), self.task('b')
        self.assertTrue(self.claim(a)[1])
        self.wait_expired()
        self.assertTrue(self.claim(b)[1])
        self.assertTrue(self.publish(b, 'b'))
        self.wait_expired()
        self.assertFalse(self.renew(a))
        self.assertFalse(self.publish(a, 'a'))
        self.assertIsNone(cache.get(self.key))
        # 之后的请求照常重新执行
        self.assertTrue(self.claim(self.task('c'))[1])

    def test_late_result_saved_when_not_taken_over(self):
        a = self.task('a')
        self.assertTrue(self.claim(a)[1])
        self.wait_expired()
        self.assertFalse(self.renew(a))
        self.assertTrue(self.publish(a, 'a', timeout=60))
        self.assertEqual(cache.get(self.key)['result'], 'a')


@override_settings(CACHES=LOCMEM_CACHES)
class LocalAsyncTaskStateTests(AsyncTaskStateTests, SimpleTestCase):
    def make_state(self):
        self.assertIsInstance(get_async_task_state(), LocalAsyncTaskState)
        return LocalAsyncTaskState()


class RedisAsyncTaskStateTests(AsyncTaskStateTests, SimpleTestCase):
    # 使用配置的 Redis 缓存, 没有 Redis 时跳过
    def make_state(self):
        backend = caches['default']
        if not isinstance(backend, RedisCache):
            self.skipTest('default cache is not redis')
        try:
            backend.client.get_client(write=True).ping()
        except Exception as e:
            self.skipTest('redis unavailable: {}'.format(e))
        self.assertIsInstance(get_async_task_state(), RedisAsyncTaskState)
        return RedisAsyncTaskState(backend)
