import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import ClassVar
from uuid import UUID

from asgiref.typing import ASGIReceiveCallable, ASGISendCallable, WebSocketScope
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from common.utils import get_logger
from common.utils.connection import Subscription
from common.websocket import SubscriptionWebsocketMixin
from .signal_handlers import new_site_msg_chan
from .site_msg import SiteMessageUtil

logger = get_logger(__name__)

# Limit concurrent ORM reads without blocking the thread used by Channels
# for session checks. Threads are started on demand, never per connection.
_snapshot_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix='site-msg')


class SiteMessageSubscription:
    """One Redis listener per worker, with a local wake-up for each open tab."""

    _start_lock = threading.Lock()
    _lock = threading.Lock()
    _listeners: ClassVar[dict[str, set['SiteMessageSubscription']]] = {}
    _redis: ClassVar[Subscription | None] = None

    def __init__(self, user_id: str, loop: asyncio.AbstractEventLoop, pending: asyncio.Event) -> None:
        self.user_id = user_id
        self.loop = loop
        self.pending = pending
        self._scheduled = False
        cls = type(self)
        # Only registrations wait for Redis. A disconnect on an ASGI loop
        # must never wait for another thread's network I/O.
        with cls._start_lock:
            with cls._lock:
                if cls._redis is not None and not cls._redis.unsubscribed:
                    cls._listeners.setdefault(user_id, set()).add(self)
                    return
            subscription = new_site_msg_chan.subscribe(cls._dispatch)
            with cls._lock:
                cls._redis = subscription
                cls._listeners.setdefault(user_id, set()).add(self)

    @classmethod
    def _dispatch(cls, message: dict[str, object]) -> None:
        users = message.get('users')
        if not isinstance(users, list):
            return
        # The listener runs on a Redis thread. Never query the ORM or send to
        # sockets here, and never carry message contents into socket tasks.
        targets = []
        with cls._lock:
            for user_id in users:
                if not isinstance(user_id, str):
                    continue
                for listener in cls._listeners.get(user_id, ()):
                    if not listener._scheduled:
                        listener._scheduled = True
                        targets.append(listener)
        for listener in targets:
            try:
                listener.loop.call_soon_threadsafe(listener._wake)
            except RuntimeError:
                # The socket's event loop shut down after the snapshot.
                listener.unsubscribe()

    def _wake(self) -> None:
        # At most one queued thread-safe callback per tab, even on a busy loop.
        with self._lock:
            self._scheduled = False
        self.pending.set()

    def unsubscribe(self) -> None:
        cls = type(self)
        with cls._lock:
            listeners = cls._listeners.get(self.user_id)
            if not listeners or self not in listeners:
                return
            listeners.remove(self)
            if not listeners:
                del cls._listeners[self.user_id]
            if cls._listeners:
                return
            subscription, cls._redis = cls._redis, None
        if subscription is not None:
            subscription.unsubscribe()


class SiteMsgWebsocket(SubscriptionWebsocketMixin, AsyncJsonWebsocketConsumer):
    refresh_every_seconds = 10
    _updates: asyncio.Task[None] | None = None
    _user_id: UUID

    async def __call__(self, scope: WebSocketScope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._updates is not None:
                self._updates.cancel()
                await asyncio.gather(self._updates, return_exceptions=True)

    def _subscribe(self, loop: asyncio.AbstractEventLoop) -> bool:
        user = self.scope.get('user')
        if user is None or not user.is_authenticated:
            return False
        self._user_id = user.id
        # Registration and any late cancellation are paired by the mixin.
        self.register_subscription(SiteMessageSubscription(str(self._user_id), loop, self._pending))
        return True

    async def connect(self) -> None:
        self._pending = asyncio.Event()
        subscribe = database_sync_to_async(self._subscribe, thread_sensitive=False, executor=_snapshot_workers)
        if not await subscribe(asyncio.get_running_loop()):
            await self.close()
            return
        await self.accept()
        await self._send_snapshot(initial=True)
        self._updates = asyncio.create_task(self._watch_updates())

    async def disconnect(self, code: int) -> None:
        if self._updates is not None:
            self._updates.cancel()
        await super().disconnect(code)

    async def receive_json(self, content: dict[str, object], **kwargs: object) -> None:
        seconds = content.get('refresh_every_seconds')
        if isinstance(seconds, (str, int, float)):
            try:
                interval = int(seconds)
            except (ValueError, OverflowError):
                return
            if interval > 0:
                self.refresh_every_seconds = interval

    def _snapshot(self, initial: bool) -> tuple[int, list[dict]]:
        user_id = self._user_id
        if initial:
            SiteMessageUtil.create_site_msgs_for_user_if_need(str(user_id))
        unread = SiteMessageUtil.get_user_unread_msgs_count(user_id)
        messages = [msg.as_data() for msg in SiteMessageUtil.get_user_display_msgs(user_id)]
        return unread, messages

    async def _send_snapshot(self, initial: bool = False) -> None:
        snapshot = database_sync_to_async(self._snapshot, thread_sensitive=False, executor=_snapshot_workers)
        unread, messages = await snapshot(initial)
        await self.send_json({'type': 'unread_count', 'unread_count': unread})
        for message in messages:
            await self.send_json({'type': 'display', 'site_msg': message})

    async def _watch_updates(self) -> None:
        # Notifications invalidate the current snapshot. Coalesce bursts while
        # a slow socket drains, then read the latest state for this user.
        while True:
            await self._pending.wait()
            self._pending.clear()
            try:
                await self._send_snapshot()
            except Exception:
                logger.exception('Failed to refresh site messages')
