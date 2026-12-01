# -*- coding: utf-8 -*-
#
import contextvars
import time
import uuid
from contextlib import contextmanager
from hashlib import md5
from threading import Event, Thread

from django.core.cache import cache
from django.db import connections
from rest_framework.response import Response

from common.utils import lazyproperty


__all__ = ['InterceptMixin', 'AsyncApiMixin']


class InterceptMixin:
    """
    Hack默认的dispatch, 让用户可以实现 self.do
    """
    def dispatch(self, request, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        request = self.initialize_request(request, *args, **kwargs)
        self.request = request
        self.headers = self.default_response_headers  # deprecate?

        try:
            self.initial(request, *args, **kwargs)

            # Get the appropriate handler method
            if request.method.lower() in self.http_method_names:
                handler = getattr(self, request.method.lower(),
                                  self.http_method_not_allowed)
            else:
                handler = self.http_method_not_allowed

            response = self.do(handler, request, *args, **kwargs)

        except Exception as exc:
            response = self.handle_exception(exc)

        self.response = self.finalize_response(request, response, *args, **kwargs)
        return self.response


class AsyncApiMixin(InterceptMixin):
    # 异步任务状态的缓存时间, 以及任务运行期间给状态续期的间隔（秒）
    async_cache_timeout = 600
    async_cache_keepalive_interval = 60
    # 续期的最长时间（秒）: 任务卡住（如外部存储一直无响应）时不再续期,
    # 状态过期后客户端再次请求可以重新执行, 不会一直卡在运行中
    async_cache_keepalive_max = 3600
    # 修改任务状态（占位、续期、写结果）时加的锁的过期时间（秒）, 只用于持锁进程异常退出时锁也能释放
    async_lock_timeout = 10

    def get_request_user_id(self):
        user = self.request.user
        if hasattr(user, 'id'):
            return str(user.id)
        return ''

    @lazyproperty
    def async_cache_key(self):
        method = self.request.method
        path = self.get_request_md5()
        user = self.get_request_user_id()
        key = '{}_{}_{}'.format(method, path, user)
        return key

    def get_request_md5(self):
        path = self.request.path
        query = {k: v for k, v in self.request.GET.items()}
        query.pop("_", None)
        query.pop('refresh', None)
        query = "&".join(["{}={}".format(k, v) for k, v in query.items()])
        full_path = "{}?{}".format(path, query)
        return md5(full_path.encode()).hexdigest()

    @lazyproperty
    def initial_data(self):
        data = {
            "status": "running",
            "start_time": time.time(),
            "key": self.async_cache_key,
            # 每次执行的唯一标识: 只有状态仍属于这次执行时, 才能续期和写结果
            "task_id": uuid.uuid4().hex,
        }
        return data

    def get_cache_data(self):
        return cache.get(self.async_cache_key)

    @contextmanager
    def async_state_lock(self, wait=0):
        """
        修改任务状态前加锁, 让"检查状态再修改"成为原子操作: 占位、续期、写结果都在锁内完成。
        拿不到锁时最多等 wait 秒, 返回是否拿到了锁
        """
        lock_key = '{}_lock'.format(self.async_cache_key)
        deadline = time.monotonic() + wait
        locked = cache.add(lock_key, 1, self.async_lock_timeout)
        while not locked and time.monotonic() < deadline:
            time.sleep(0.05)
            locked = cache.add(lock_key, 1, self.async_lock_timeout)
        try:
            yield locked
        finally:
            if locked:
                cache.delete(lock_key)

    def claim_async_task(self, refresh=False):
        """
        没有任务状态时占位启动任务; refresh 时还会丢弃已完成（ok / error）的结果重新执行。
        任务还在运行时复用当前任务, 保证同一时刻只有一个任务在执行。
        返回 (缓存的任务状态, 是否由当前请求启动任务)
        """
        with self.async_state_lock() as locked:
            if not locked:
                # 其他请求正在占位, 或任务正在写结果, 当前请求按运行中返回, 客户端稍后再查
                return None, False
            data = cache.get(self.async_cache_key)
            if data and (not refresh or data.get('status') == 'running'):
                return data, False
            cache.set(self.async_cache_key, self.initial_data, self.async_cache_timeout)
            return None, True

    def is_own_async_state(self, data):
        task_id = self.initial_data.get('task_id')
        return bool(data) and task_id is not None and data.get('task_id') == task_id

    def set_async_result(self, data):
        """
        状态仍属于这次执行时才写结果。超过续期上限的任务, 状态过期后可能已经有新的执行,
        这时旧任务的结果直接丢弃, 不覆盖新执行的状态或结果; 状态过期后还没有新的执行时照常写入
        """
        with self.async_state_lock(wait=self.async_lock_timeout) as locked:
            if not locked:
                return False
            current = cache.get(self.async_cache_key)
            if current and not self.is_own_async_state(current):
                return False
            cache.set(self.async_cache_key, data, self.async_cache_timeout)
            return True

    def do(self, handler, *args, **kwargs):
        if not self.is_need_async():
            return handler(*args, **kwargs)
        resp = self.do_async(handler, *args, **kwargs)
        self.async_callback(*args, **kwargs)
        return resp

    def is_need_refresh(self):
        if self.request.GET.get("refresh"):
            return True
        return False

    def is_need_async(self):
        return False

    def async_callback(self, *args, **kwargs):
        pass

    def do_async(self, handler, *args, **kwargs):
        refresh = self.is_need_refresh()
        data = None if refresh else self.get_cache_data()
        claimed = False
        if not data:
            data, claimed = self.claim_async_task(refresh)
        if claimed:
            ctx = contextvars.copy_context()
            t = Thread(
                target=ctx.run,
                args=(self.do_in_thread_with_keepalive, handler, *args),
                kwargs=kwargs
            )
            t.start()
        if not data:
            resp = Response(self.initial_data)
            return resp
        status = data.get("status")
        resp = data.get("resp")
        if status == "ok" and resp:
            resp = Response(**resp)
        else:
            resp = Response(data)
        return resp

    def do_in_thread_with_keepalive(self, handler, *args, **kwargs):
        # 任务可能比状态缓存时间还长（如从外部存储下载大录像），运行期间定期给状态续期，
        # 否则缓存过期后，客户端的下一次轮询会再启动一个线程重复执行同样的任务
        done = Event()
        Thread(target=self._keep_async_cache_alive, args=(done,), daemon=True).start()
        try:
            self.do_in_thread(handler, *args, **kwargs)
        finally:
            done.set()

    def _keep_async_cache_alive(self, done):
        deadline = time.monotonic() + self.async_cache_keepalive_max
        while not done.wait(self.async_cache_keepalive_interval):
            if time.monotonic() >= deadline:
                break
            try:
                with self.async_state_lock() as locked:
                    if not locked:
                        continue
                    if not self.is_own_async_state(cache.get(self.async_cache_key)):
                        # 状态已过期, 或已经属于新的执行, 不再续期
                        break
                    cache.touch(self.async_cache_key, self.async_cache_timeout)
            except Exception:
                pass

    def do_in_thread(self, handler, *args, **kwargs):
        # 运行状态在占位时已经写入, 这里只写结果
        data = dict(self.initial_data)
        try:
            response = handler(*args, **kwargs)
            data["status"] = "ok"
            data["resp"] = {
                "data": response.data,
                "status": response.status_code
            }
            self.set_async_result(data)
        except Exception as e:
            data["error"] = str(e)
            data["status"] = "error"
            self.set_async_result(data)
        finally:
            # 后台线程不在 Django 请求周期内，不会自动关闭数据库连接，
            # 不关的话连接会一直保留到线程对象被回收
            connections.close_all()

