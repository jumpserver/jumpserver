# -*- coding: utf-8 -*-
#
"""
异步接口任务状态的占位、续期和写结果。

每个任务在缓存里有两条记录:
- 状态 (key): 客户端轮询读取的内容, 运行中或执行结果
- 所有权记录 (key_owner): 当前执行的 task_id, 以及它是否还在运行; 比状态保留得更久

只有所有权记录仍是自己时才能续期和写结果。task_id 不会重复, 一旦有新的执行占位,
旧执行就再也写不进去, 即使新执行的结果之后也过期了; 所有权记录过期只会让迟到的结果被丢弃。
检查所有权和写入在同一个原子操作里完成。
"""
from threading import Lock

from django.core.cache import DEFAULT_CACHE_ALIAS, cache, caches
from django_redis.cache import RedisCache

__all__ = ['get_async_task_state']

RUNNING = 'running'
DONE = 'done'

# KEYS[1] 状态, KEYS[2] 所有权记录 (hash: task 为 task_id, status 为 running / done)
# ARGV: 初始状态, 状态过期时间, task_id, 所有权记录过期时间, 是否 refresh (1 / 0)
# 已有状态时复用; refresh 时只复用运行中的任务, 已完成的结果丢弃重新执行
CLAIM_SCRIPT = """
local state = redis.call('GET', KEYS[1])
if state and (ARGV[5] == '0' or redis.call('HGET', KEYS[2], 'status') == 'running') then
    return {0, state}
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
redis.call('DEL', KEYS[2])
redis.call('HSET', KEYS[2], 'task', ARGV[3], 'status', 'running')
redis.call('EXPIRE', KEYS[2], ARGV[4])
return {1}
"""

# ARGV: task_id, 状态过期时间, 所有权记录过期时间
RENEW_SCRIPT = """
if redis.call('HGET', KEYS[2], 'task') ~= ARGV[1] or redis.call('EXPIRE', KEYS[1], ARGV[2]) == 0 then
    return 0
end
redis.call('EXPIRE', KEYS[2], ARGV[3])
return 1
"""

# ARGV: task_id, 结果, 状态过期时间, 所有权记录过期时间
PUBLISH_SCRIPT = """
if redis.call('HGET', KEYS[2], 'task') ~= ARGV[1] then
    return 0
end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
redis.call('HSET', KEYS[2], 'status', 'done')
redis.call('EXPIRE', KEYS[2], ARGV[4])
return 1
"""


def get_owner_key(key):
    return '{}_owner'.format(key)


class RedisAsyncTaskState:
    """每个操作是一个 Lua 脚本, 检查所有权和写入在 Redis 里原子执行"""

    def __init__(self, backend):
        self.backend = backend

    def run_script(self, script, key, *args):
        client = self.backend.client
        keys = [client.make_key(key), client.make_key(get_owner_key(key))]
        return client.get_client(write=True).register_script(script)(keys=keys, args=args)

    def claim(self, key, data, timeout, owner_timeout, refresh):
        encoded = self.backend.client.encode(data)
        result = self.run_script(
            CLAIM_SCRIPT, key, encoded, timeout, data['task_id'], owner_timeout, int(bool(refresh))
        )
        if result[0] == 1:
            return None, True
        return self.backend.client.decode(result[1]), False

    def renew(self, key, task_id, timeout, owner_timeout):
        return self.run_script(RENEW_SCRIPT, key, task_id, timeout, owner_timeout) == 1

    def publish(self, key, task_id, data, timeout, owner_timeout):
        encoded = self.backend.client.encode(data)
        return self.run_script(PUBLISH_SCRIPT, key, task_id, encoded, timeout, owner_timeout) == 1


class LocalAsyncTaskState:
    """
    其他缓存（如测试使用的 LocMem）只在当前进程内共享, 用进程内的锁让检查和写入成为原子操作。
    JumpServer 运行时使用 Redis, 走 RedisAsyncTaskState
    """
    lock = Lock()

    @staticmethod
    def is_owner(owner, task_id):
        return bool(owner) and owner.get('task') == task_id

    def claim(self, key, data, timeout, owner_timeout, refresh):
        owner_key = get_owner_key(key)
        with self.lock:
            state = cache.get(key)
            if state and (not refresh or (cache.get(owner_key) or {}).get('status') == RUNNING):
                return state, False
            cache.set(key, data, timeout)
            cache.set(owner_key, {'task': data['task_id'], 'status': RUNNING}, owner_timeout)
            return None, True

    def renew(self, key, task_id, timeout, owner_timeout):
        owner_key = get_owner_key(key)
        with self.lock:
            if not self.is_owner(cache.get(owner_key), task_id) or not cache.touch(key, timeout):
                return False
            cache.touch(owner_key, owner_timeout)
            return True

    def publish(self, key, task_id, data, timeout, owner_timeout):
        owner_key = get_owner_key(key)
        with self.lock:
            owner = cache.get(owner_key)
            if not self.is_owner(owner, task_id):
                return False
            cache.set(key, data, timeout)
            cache.set(owner_key, dict(owner, status=DONE), owner_timeout)
            return True


def get_async_task_state():
    backend = caches[DEFAULT_CACHE_ALIAS]
    if isinstance(backend, RedisCache):
        return RedisAsyncTaskState(backend)
    return LocalAsyncTaskState()
