import json
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import redis
from django.core.cache import caches
from redis.client import PubSub

from common.db.utils import safe_db_connection
from common.utils import get_logger

logger = get_logger(__name__)

PUBSUB_POLL_INTERVAL = 0.2

InvalidationHandlers = dict[str, Callable[[Any], None]]


@dataclass
class _ForkSubscriptionEntry:
    pb: 'RedisPubSub'
    next_cb: Callable[[Any], object] | InvalidationHandlers
    error_cb: Callable[[dict[str, Any], Any], object] | None
    complete_cb: Callable[[], object] | None
    on_reconnect: Callable[[], object] | None
    subscription: 'Subscription | None' = None


_fork_registry_lock = threading.Lock()
_fork_subscriptions: list[_ForkSubscriptionEntry] = []


def _disconnect_redis_pools_after_fork() -> None:
    for alias in list(caches):
        try:
            cache_backend = caches[alias]
            client_wrapper = getattr(cache_backend, 'client', None)
            if client_wrapper is None:
                continue
            client = client_wrapper.get_client()
            pool = getattr(client, 'connection_pool', None)
            if pool is not None:
                pool.disconnect()
        except Exception as exc:
            logger.warning('Disconnect Redis pool for cache %s after fork failed: %s', alias, exc)


def _run_reconnect_callback(channel: object, on_reconnect: Callable[[], object] | None) -> None:
    if on_reconnect is None:
        return
    try:
        with safe_db_connection():
            on_reconnect()
    except Exception:
        logger.exception('PubSub on_reconnect callback failed for channel %s', channel)


def reinitialize_pubsubs_after_fork() -> None:
    """Re-create long-lived PubSub listeners after POSIX fork without closing parent sockets."""
    global _fork_registry_lock
    # Replace the inherited lock before acquire; the parent may have held it at fork.
    _fork_registry_lock = threading.Lock()
    _disconnect_redis_pools_after_fork()
    with _fork_registry_lock:
        entries = list(_fork_subscriptions)
    for entry in entries:
        old_sub = entry.subscription
        if old_sub is not None:
            old_sub._stopped.set()
            # Detach inherited socket reference so parent FDs never receive QUIT/UNSUBSCRIBE.
            old_sub.sub.connection = None
        try:
            new_sub = entry.pb.subscribe(
                entry.next_cb,
                error=entry.error_cb,
                complete=entry.complete_cb,
                on_reconnect=entry.on_reconnect,
                reinit_on_fork=False,
            )
            new_sub._fork_entry = entry
            with _fork_registry_lock:
                entry.subscription = new_sub
            _run_reconnect_callback(entry.pb.ch, entry.on_reconnect)
        except Exception:
            logger.exception('Reinitialize PubSub listener after fork failed for channel %s', entry.pb.ch)


def get_redis_client(db=0, *, cache_alias='default'):
    client = caches[cache_alias].client.get_client()
    assert isinstance(client, redis.Redis)
    return client


class RedisPubSub:
    def __init__(self, ch, db=10):
        self.ch = ch
        self.db = db
        self.redis = get_redis_client(db)

    def _new_pubsub(self):
        ps = get_redis_client(self.db, cache_alias='pubsub').pubsub()
        try:
            ps.subscribe(self.ch)
        except BaseException:
            ps.close()
            raise
        return ps

    def subscribe(
        self,
        _next: Callable[[Any], object] | InvalidationHandlers,
        error: Callable[[dict[str, Any], Any], object] | None = None,
        complete: Callable[[], object] | None = None,
        on_reconnect: Callable[[], object] | None = None,
        reinit_on_fork: bool = False,
    ) -> 'Subscription':
        try:
            ps = self._new_pubsub()
        except redis.ConnectionError as exc:
            # redis-py 5.0 reports pool exhaustion as a generic ConnectionError.
            # Allow a closing listener to finish its read before retrying once.
            if str(exc) != 'Too many connections':
                raise
            time.sleep(PUBSUB_POLL_INTERVAL + 0.05)
            ps = self._new_pubsub()
        sub = Subscription(self, ps)
        entry: _ForkSubscriptionEntry | None = None
        if reinit_on_fork:
            entry = _ForkSubscriptionEntry(
                pb=self,
                next_cb=_next,
                error_cb=error,
                complete_cb=complete,
                on_reconnect=on_reconnect,
                subscription=sub,
            )
            sub._fork_entry = entry
            with _fork_registry_lock:
                _fork_subscriptions.append(entry)
        try:
            sub.keep_handle_msg(_next, error, complete, on_reconnect=on_reconnect)
        except BaseException:
            sub.unsubscribe()
            raise
        return sub

    def publish(self, data):
        data_json = json.dumps(data)
        self.redis.publish(self.ch, data_json)
        return True

    @classmethod
    def subscribe_invalidations(cls, handlers: InvalidationHandlers) -> 'Subscription':
        """Share one reader for fast local invalidations. None requests a full refresh."""
        # Long-lived django_ready listener: recreate after prefork without closing parent sockets.
        # Cache catch-up after reconnect/fork is handled by SUBSCRIBE acknowledgements
        # in Subscription._handle_invalidation, so on_reconnect is left unset to avoid
        # running the same invalidation handlers twice.
        return cls(list(handlers)).subscribe(handlers, reinit_on_fork=True)


class Subscription:
    def __init__(self, pb: RedisPubSub, sub: PubSub):
        self.pb = pb
        self.ch = pb.ch
        self.sub = sub
        self._stopped = threading.Event()
        self._pubsub_lock = threading.Lock()
        self._fork_entry: _ForkSubscriptionEntry | None = None

    @property
    def unsubscribed(self):
        return self._stopped.is_set()

    @staticmethod
    def _handle_invalidation(handlers: InvalidationHandlers, msg: dict[str, Any]) -> None:
        if msg['type'] not in ('message', 'subscribe'):
            return
        channel = msg['channel']
        try:
            if isinstance(channel, bytes):
                channel = channel.decode()
            # Redis cannot replay missed invalidations. Flush each cache on its
            # SUBSCRIBE acknowledgement, including transparent redis-py reconnects.
            item = json.loads(msg['data']) if msg['type'] == 'message' else None
            handlers[channel](item)
        except Exception:
            logger.exception('Local cache invalidation failed for %s', channel)

    def _handle_msg(
        self,
        _next: Callable[[Any], object] | InvalidationHandlers,
        error: Callable[[dict[str, Any], Any], object] | None,
        complete: Callable[[], object] | None,
        on_reconnect: Callable[[], object] | None = None,
    ) -> None:
        """
        handle arg is the pub published
        :param _next: next msg handler
        :param error: error msg handler
        :param complete: complete msg handler
        :param on_reconnect: callback executed after a successful reconnect
        :return:
        """
        if error is None:
            error = lambda m, i: None

        if complete is None:
            complete = lambda: None

        rejections = 0
        try:
            while not self.unsubscribed:
                try:
                    while not self.unsubscribed and self.sub.subscribed:
                        # Serialize PubSub I/O and cleanup; user callbacks do not
                        # hold this lock, so cancelling a slow callback releases Redis.
                        with self._pubsub_lock:
                            if self.unsubscribed:
                                break
                            msg = self.sub.get_message(timeout=PUBSUB_POLL_INTERVAL)
                        try:
                            if self.unsubscribed:
                                break
                            if not msg:
                                continue
                            if isinstance(_next, dict):
                                rejections = 0
                                self._handle_invalidation(_next, msg)
                                continue
                            if msg['type'] != 'message':
                                continue
                            item = None
                            try:
                                item = json.loads(msg['data'].decode())
                                with safe_db_connection():
                                    _next(item)
                            except Exception as e:
                                error(msg, item)
                                logger.error('Subscribe handler handle msg error: {}'.format(e))
                        finally:
                            # An idle listener may wait indefinitely for another message.
                            msg = item = None
                    break
                except Exception as e:
                    if self.unsubscribed:
                        break
                    logger.error('Consume msg error: {}'.format(e))
                    # A rejected SUBSCRIBE surfaces on the first read, after
                    # _new_pubsub has returned. Avoid a tight reconnect loop.
                    if isinstance(_next, dict) and isinstance(e, redis.ResponseError):
                        rejections += 1
                        if self._stopped.wait(min(rejections * 2, 30) + random.uniform(0, 1)):
                            break
                    if not self.retry():
                        break
                    if not self.unsubscribed:
                        _run_reconnect_callback(self.ch, on_reconnect)
        finally:
            self._stopped.set()
            with self._pubsub_lock:
                self._close_pubsub()
            try:
                complete()
            except Exception as e:
                logger.error('Complete subscribe error: {}'.format(e))

    def keep_handle_msg(
        self,
        _next: Callable[[Any], object] | InvalidationHandlers,
        error: Callable[[dict[str, Any], Any], object] | None,
        complete: Callable[[], object] | None,
        on_reconnect: Callable[[], object] | None = None,
    ) -> threading.Thread:
        t = threading.Thread(target=self._handle_msg, args=(_next, error, complete, on_reconnect))
        t.daemon = True
        t.start()
        return t

    def unsubscribe(self) -> None:
        self._stopped.set()
        entry = self._fork_entry
        if entry is not None:
            with _fork_registry_lock:
                if entry.subscription is self and entry in _fork_subscriptions:
                    _fork_subscriptions.remove(entry)
        # Do not block the ASGI event loop waiting for an in-flight Redis read.
        # The listener's finally handles that case once its bounded read finishes.
        if self._pubsub_lock.acquire(blocking=False):
            try:
                self._close_pubsub()
            finally:
                self._pubsub_lock.release()

    def _close_pubsub(self):
        # Called with _pubsub_lock held; Redis PubSub.reset is not thread-safe.
        if self.sub.connection is None:
            return
        try:
            self.sub.close()
        except Exception as e:
            logger.warning(f'Unsubscribe msg error: {e}')

    def retry(self):
        logger.info('Retry subscribe channel: {}'.format(self.ch))
        with self._pubsub_lock:
            self._close_pubsub()
        times = 0
        while not self.unsubscribed:
            try:
                with self._pubsub_lock:
                    if self.unsubscribed:
                        break
                    # Keep the original Subscription handle and its stop signal.
                    self.sub = self.pb._new_pubsub()
                return not self.unsubscribed
            except Exception as e:
                logger.error('Retry #{} {} subscribe channel error: {}'.format(times, self.ch, e))
                times += 1
                # Stagger retries across subscribers after a shared Redis outage.
                delay = min(times * 2, 30) + random.uniform(0, 1)
                if self._stopped.wait(delay):
                    break
        return False
