"""Leader-elected Celery Beat, shared by the standalone process and the embedded worker thread.

Only the holder of ``BEAT_LOCK_KEY`` schedules. Standalone and embedded Beat use the same
Redis lease, so nodes with either mode can be mixed during a rolling change.
"""

import logging
import os
import signal
import threading
import time
from collections.abc import Callable
from typing import Any

from celery import Celery, signals
from celery.beat import Service

logger = logging.getLogger(__name__)

BEAT_LOCK_KEY = 'beat-distribute-start-lock'
BEAT_LOCK_EXPIRE = 60
BEAT_RENEW_INTERVAL = 20
BEAT_MAX_INTERVAL = 60
BEAT_SCHEDULER = 'django_celery_beat.schedulers:DatabaseScheduler'


class BeatLeaseLost(RuntimeError):
    pass


def _terminate_process() -> None:
    print('Beat lease renewal failed; stopping scheduler', flush=True)
    os.kill(os.getpid(), signal.SIGTERM)


class BeatLease:
    """Renew the leader lease and report loss through ``on_lost``."""

    def __init__(
        self, lock: Any, on_lost: Callable[[], None] = _terminate_process,
        renew_interval: float = BEAT_RENEW_INTERVAL,
    ) -> None:
        self.lock = lock
        self.on_lost = on_lost
        self.renew_interval = renew_interval
        self.lost = threading.Event()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._renew, name='beat-lease', daemon=True)

    def check(self) -> None:
        if self.lost.is_set():
            raise BeatLeaseLost('Beat leader lease was lost')
        try:
            owned = self.lock.get_owner_id() == self.lock.id
        except Exception as exc:
            self.lost.set()
            raise BeatLeaseLost('Unable to verify Beat leader lease') from exc
        if not owned:
            self.lost.set()
            raise BeatLeaseLost('Beat leader lease was lost')

    def _renew(self) -> None:
        while not self.stopping.wait(self.renew_interval):
            try:
                # extend checks the owner token atomically; never reacquire here.
                self.lock.extend(expire=BEAT_LOCK_EXPIRE)
            except Exception:
                if not self.stopping.is_set():
                    self.lost.set()
                    self.on_lost()
                return

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()
        # A broken Redis connection must not prevent shutdown forever.
        if self.thread.ident is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=5)


def leased_database_scheduler(lease: BeatLease) -> type:
    # Import only after Celery has initialized Django and its task loader.
    from django_celery_beat.schedulers import DatabaseScheduler

    class LeasedDatabaseScheduler(DatabaseScheduler):
        def tick(self, *args: Any, **kwargs: Any) -> float:
            lease.check()
            return super().tick(*args, **kwargs)

        def reserve(self, *args: Any, **kwargs: Any) -> Any:
            lease.check()
            return super().reserve(*args, **kwargs)

        def apply_async(self, *args: Any, **kwargs: Any) -> Any:
            lease.check()
            return super().apply_async(*args, **kwargs)

        def sync(self) -> None:
            # A former leader must not overwrite the new leader's schedule state.
            try:
                lease.check()
            except BeatLeaseLost:
                return
            return super().sync()

    return LeasedDatabaseScheduler


def new_beat_lock() -> Any:
    from django.core.cache import cache

    return cache.lock(BEAT_LOCK_KEY, expire=BEAT_LOCK_EXPIRE, auto_renewal=False)


class InterruptibleBeatService(Service):
    """Celery's Service sleeps between ticks; wait on the shutdown event so stop is immediate."""

    def start(self, embedded_process: bool = False) -> None:
        signals.beat_init.send(sender=self)
        try:
            while not self._is_shutdown.is_set():
                interval = self.scheduler.tick()
                if interval and interval > 0.0:
                    self._is_shutdown.wait(interval)
                    if self.scheduler.should_sync():
                        self.scheduler._do_sync()
        finally:
            self.sync()


class EmbeddedBeat:
    """Run Beat in a worker thread whenever this worker holds the leader lease.

    The thread polls for the lease, schedules while it holds it, and goes back to standby when
    the lease is lost. Losing the lease stops only Beat, never the worker.
    """

    def __init__(
        self, app: Celery, lock_factory: Callable[[], Any] = new_beat_lock,
        service_factory: Callable[[BeatLease], Service] | None = None,
        retry_interval: float = 1, renew_interval: float = BEAT_RENEW_INTERVAL,
        error_backoff: float = 5,
    ) -> None:
        self.app = app
        self.lock_factory = lock_factory
        self.service_factory = service_factory or self._default_service
        self.retry_interval = retry_interval
        self.renew_interval = renew_interval
        self.error_backoff = error_backoff
        self._stopping = threading.Event()
        self._service_lock = threading.Lock()
        self._service: Service | None = None
        self.is_leader = threading.Event()
        self.thread = threading.Thread(target=self._run, name='embedded-beat', daemon=True)

    def _default_service(self, lease: BeatLease) -> Service:
        return InterruptibleBeatService(
            self.app, max_interval=BEAT_MAX_INTERVAL, scheduler_cls=leased_database_scheduler(lease),
        )

    def start(self) -> None:
        if self.thread.ident is None:
            self.thread.start()

    def stop(self, timeout: float | None = None) -> None:
        """Stop scheduling. With a timeout, also wait for the lease to be released."""
        self._stopping.set()
        self._stop_service()
        if timeout is not None and self.thread.ident is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout)

    def _stop_service(self) -> None:
        with self._service_lock:
            service = self._service
        if service is not None:
            service.stop()

    def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                lock = self.lock_factory()
                acquired = lock.acquire(blocking=False)
            except Exception:
                logger.exception('Embedded beat: unable to acquire leader lease')
                acquired = False
            if not acquired:
                self._stopping.wait(self.retry_interval)
                continue
            self._lead(lock)

    def _lead(self, lock: Any) -> None:
        lease = BeatLease(lock, on_lost=self._stop_service, renew_interval=self.renew_interval)
        failed = False
        try:
            service = self.service_factory(lease)
            with self._service_lock:
                self._service = service
            # stop() may have run before the service was visible to it.
            if self._stopping.is_set():
                return
            lease.start()
            self.is_leader.set()
            logger.info('Embedded beat: acquired leader lease, scheduling')
            service.start()
            if lease.lost.is_set():
                logger.warning('Embedded beat: leader lease lost, standing by')
        except BeatLeaseLost:
            logger.warning('Embedded beat: leader lease lost, standing by')
        except Exception:
            failed = True
            logger.exception('Embedded beat: scheduler stopped unexpectedly, retrying')
        finally:
            self.is_leader.clear()
            with self._service_lock:
                self._service = None
            lease.stop()
            try:
                lock.release()
            except Exception:
                # Token-checked release never removes another leader's lock.
                logger.warning('Embedded beat: unable to release lease; it will expire by TTL')
            self._close_db_connections()
        if failed:
            # Back off after releasing the lease so another node can take over meanwhile.
            self._stopping.wait(self.error_backoff)

    @staticmethod
    def _close_db_connections() -> None:
        try:
            from django.db import connections

            connections.close_all()
        except Exception:
            pass


def install_embedded_beat(app: Celery) -> EmbeddedBeat:
    """Start Beat with the worker and stop it before the worker exits."""
    beat = EmbeddedBeat(app)

    @signals.worker_ready.connect(weak=False)
    def start_embedded_beat(**kwargs: Any) -> None:
        beat.start()

    @signals.worker_shutting_down.connect(weak=False)
    def stop_scheduling(**kwargs: Any) -> None:
        # Runs inside the signal handler: only flag the stop here.
        beat.stop()

    @signals.worker_shutdown.connect(weak=False)
    def release_lease(**kwargs: Any) -> None:
        beat.stop(timeout=10)

    return beat


def wait_for_lock(lock: Any, poll_interval: float = 1) -> None:
    # Redis socket timeouts can be shorter than the previous leader's TTL.
    # Poll atomically instead of blocking in BLPOP until that lease expires.
    while not lock.acquire(blocking=False):
        time.sleep(poll_interval)
