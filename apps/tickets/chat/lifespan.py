"""One renewable listener per installation, owned by an ASGI worker."""
import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from channels.db import database_sync_to_async
from django.core.cache import cache

from common.utils import get_logger
from common.utils.connection import get_redis_client
from settings.models import Setting
from settings.signals import setting_changed
from . import channels
from .streams import InvalidCredentials, Session

logger = get_logger(__name__)
LEASE_SECONDS = 30
RENEW_INTERVAL = 4
REFRESH_INTERVAL = 60
FIELDS = {key for ch, fields in channels.APP_FIELDS.items() for key in (
    'AUTH_' + ch.upper(), ch.upper() + '_TICKET_APPROVAL', *fields, *channels.CONNECTION_FIELDS[ch],
)}


def refresh_settings() -> None:
    # Restore changes missed during a Redis pub/sub disconnect.
    for row in Setting.objects.filter(name__in=FIELDS):
        row.refresh_setting()


class Listener:
    def __init__(self, channel: str, signature: str) -> None:
        self.channel = channel
        self.signature = signature
        self.status_key = 'ticket-chat:status:' + signature
        self.lock_key = cache.make_key('ticket-chat:owner:' + channel + ':' + channels.application(channel))
        self.expires = 0.0
        self.status = 'connecting'
        self.connected_at = 0.0

    def owned(self) -> bool:
        return time.monotonic() < self.expires and channels.enabled(self.channel)

    def ready(self) -> None:
        self.status = 'connected'
        self.connected_at = time.monotonic()

    async def maintain(self) -> None:
        delay = 1
        while self.owned():
            self.connected_at = 0
            try:
                await Session(self.channel, self.signature, self.owned).run(self.ready)
            except InvalidCredentials:
                self.status = 'auth_error'
                logger.warning('Invalid %s ticket connection credentials', self.channel)
                await asyncio.Event().wait()  # Replaced on configuration change.
            except Exception as exc:
                # Exceptions can contain provider-issued WebSocket URLs with bearer tokens.
                logger.warning('%s ticket connection interrupted (%s)', self.channel, type(exc).__name__)
            self.status = 'reconnecting'
            if self.connected_at and time.monotonic() - self.connected_at >= 30:
                delay = 1
            await asyncio.sleep(random.uniform(delay / 2, delay))
            delay = min(30, delay * 2)

    def acquire(self) -> Any:
        lock = get_redis_client().lock(self.lock_key, timeout=LEASE_SECONDS, thread_local=False)
        return lock if lock.acquire(blocking=False) else None

    async def lead(self, lock: Any) -> None:
        session = asyncio.create_task(self.maintain())
        try:
            while not session.done():
                await asyncio.to_thread(cache.set, self.status_key, self.status, 12)
                await asyncio.sleep(RENEW_INTERVAL)
                if not self.owned():
                    break
                started = time.monotonic()
                async with asyncio.timeout(5):
                    if not await asyncio.to_thread(lock.reacquire):
                        break
                self.expires = started + LEASE_SECONDS
        finally:
            self.expires = 0
            session.cancel()
            await asyncio.gather(session, return_exceptions=True)
            with suppress(Exception):
                if await asyncio.to_thread(lock.owned):
                    await asyncio.to_thread(cache.delete, self.status_key)
                    await asyncio.to_thread(lock.release)

    async def run(self) -> None:
        while channels.fingerprint(self.channel) == self.signature:
            try:
                started = time.monotonic()
                lock = await asyncio.to_thread(self.acquire)
                if lock:
                    self.status = 'connecting'
                    self.expires = started + LEASE_SECONDS
                    await self.lead(lock)
            except Exception as exc:
                logger.warning('%s ticket listener lease unavailable (%s)', self.channel, type(exc).__name__)
            await asyncio.sleep(random.uniform(4, 6))


async def supervise(changed: asyncio.Event) -> None:
    active: dict[str, tuple[str, asyncio.Task]] = {}
    try:
        while True:
            changed.clear()
            signatures = {channel: channels.fingerprint(channel) for channel in channels.APP_FIELDS}
            if any(signatures.values()) and not await database_sync_to_async(channels.check_license)():
                signatures.clear()
            for channel in channels.APP_FIELDS:
                signature = signatures.get(channel, '')
                previous = active.get(channel)
                if previous:
                    old, task = previous
                    if old == signature and not task.done():
                        continue
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    del active[channel]
                if signature:
                    listener = Listener(channel, signature)
                    active[channel] = signature, asyncio.create_task(listener.run())
            try:
                await asyncio.wait_for(changed.wait(), timeout=REFRESH_INTERVAL)
                await asyncio.sleep(0.2)  # Coalesce fields from a single settings transaction.
            except TimeoutError:
                try:
                    await database_sync_to_async(refresh_settings)()
                except Exception:
                    logger.warning('Could not refresh ticket connection settings')
    finally:
        for _, task in active.values():
            task.cancel()
        await asyncio.gather(*(task for _, task in active.values()), return_exceptions=True)


async def lifespan(scope: dict, receive: Callable[[], Awaitable[dict]], send: Callable[[dict], Awaitable[None]]) -> None:
    if (await receive())['type'] != 'lifespan.startup':
        return
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()

    def notify(sender: object, name: str, **kwargs: object) -> None:
        if name in FIELDS and not loop.is_closed():
            loop.call_soon_threadsafe(changed.set)

    setting_changed.connect(notify, weak=False)
    supervisor = asyncio.create_task(supervise(changed))
    try:
        await send({'type': 'lifespan.startup.complete'})
        await receive()
    finally:
        setting_changed.disconnect(notify)
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)
    await send({'type': 'lifespan.shutdown.complete'})
