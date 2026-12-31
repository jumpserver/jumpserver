import json
import random
import threading
import time
from collections.abc import Callable
from typing import Any

import redis
from django.core.cache import caches
from redis.client import PubSub

from common.db.utils import safe_db_connection
from common.utils import get_logger

logger = get_logger(__name__)

PUBSUB_POLL_INTERVAL = 0.2

InvalidationHandlers = dict[str, Callable[[Any], None]]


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
        *,
        on_subscribe: Callable[[], object] | None = None,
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
        sub = Subscription(self, ps, on_subscribe=on_subscribe)
        try:
            sub.keep_handle_msg(_next, error, complete)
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
        return cls(list(handlers)).subscribe(handlers)


class Subscription:
    def __init__(
        self, pb: RedisPubSub, sub: PubSub, *, on_subscribe: Callable[[], object] | None = None,
    ) -> None:
        self.pb = pb
        self.ch = pb.ch
        self.sub = sub
        self.on_subscribe = on_subscribe
        self._stopped = threading.Event()
        self._pubsub_lock = threading.Lock()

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
    ) -> None:
        """
        handle arg is the pub published
        :param _next: next msg handler
        :param error: error msg handler
        :param complete: complete msg handler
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
                            item = None
                            try:
                                # Reconnects also produce a SUBSCRIBE acknowledgement. Handle it
                                # on the reader so messages arriving during a snapshot stay queued.
                                if msg['type'] == 'subscribe' and self.on_subscribe:
                                    self.on_subscribe()
                                elif msg['type'] == 'message':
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
        finally:
            self._stopped.set()
            with self._pubsub_lock:
                self._close_pubsub()
            try:
                complete()
            except Exception as e:
                logger.error('Complete subscribe error: {}'.format(e))

    def keep_handle_msg(self, _next, error, complete):
        t = threading.Thread(target=self._handle_msg, args=(_next, error, complete))
        t.daemon = True
        t.start()
        return t

    def unsubscribe(self):
        self._stopped.set()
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
