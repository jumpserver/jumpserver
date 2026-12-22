"""Run the database scheduler in one elected worker without using a task slot."""

import logging
import threading
from collections.abc import Callable

from celery import Celery, signals
from celery.beat import Service
from django.conf import settings
from django.db import connections
from django.utils.translation import override

from common.beat import (
    BEAT_MAX_INTERVAL, BEAT_RENEW_INTERVAL, BeatLease, BeatLeaseLost, BeatLock,
    leased_database_scheduler, new_beat_lock,
)

logger = logging.getLogger(__name__)


def run_scheduler(app: Celery, lease: BeatLease, wake: threading.Event) -> None:
    from orgs.utils import tmp_to_root_org

    class EmbeddedScheduler(leased_database_scheduler(lease)):
        # Publish through the worker app's producer pool instead of opening
        # a dedicated broker connection for every leadership term.
        producer = None

    # Periodic jobs must never inherit a pool thread's previous user organization.
    with tmp_to_root_org(), override(settings.LANGUAGE_CODE):
        service = Service(app, scheduler_cls=EmbeddedScheduler, max_interval=BEAT_MAX_INTERVAL)
        scheduler = service.scheduler
        try:
            # Persist each dispatch so a successor sees the latest last_run_at.
            scheduler.sync_every_tasks = 1
            signals.beat_init.send(sender=service)
            lease.start_queue_depth_monitor()
            while not wake.is_set():
                interval = scheduler.tick()
                if interval > 0:
                    wake.wait(interval)
        finally:
            try:
                scheduler.close()
            finally:
                # django-celery-beat registers a bound sync method at process exit.
                # A worker can serve multiple terms without exiting.
                finalizer = getattr(scheduler, '_finalize', None)
                if finalizer is not None:
                    finalizer.cancel()


class EmbeddedBeat:
    def __init__(
        self, app: Celery, lock_factory: Callable[[], BeatLock] = new_beat_lock,
        schedule: Callable[[Celery, BeatLease, threading.Event], None] = run_scheduler,
        retry_interval: float = 1, renew_interval: float = BEAT_RENEW_INTERVAL,
    ) -> None:
        self.app = app
        self.lock_factory = lock_factory
        self.schedule = schedule
        self.retry_interval = retry_interval
        self.renew_interval = renew_interval
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._run, name='embedded-beat', daemon=True)

    def start(self) -> None:
        if self.thread.ident is None and not self.stopping.is_set():
            self.thread.start()

    def stop(self, timeout: float | None = None) -> None:
        self.stopping.set()
        self.wake.set()
        if timeout is not None and self.thread.ident is not None:
            self.thread.join(timeout)

    def _run(self) -> None:
        self.app.set_current()
        while not self.stopping.is_set():
            try:
                lock = self.lock_factory()
                if lock.acquire(blocking=False):
                    self._lead(lock)
            except BeatLeaseLost:
                logger.warning('Embedded beat lost its lease, returning to standby')
            except Exception:
                logger.exception('Embedded beat failed, retrying after releasing the lease')
            self.stopping.wait(self.retry_interval)

    def _lead(self, lock: BeatLock) -> None:
        self.wake.clear()
        lease = BeatLease(lock, on_lost=self.wake.set, renew_interval=self.renew_interval)
        try:
            if self.stopping.is_set():
                return
            lease.start()
            lease.check()
            logger.info('Embedded beat acquired the scheduling lease')
            self.schedule(self.app, lease, self.wake)
            if lease.lost.is_set():
                raise BeatLeaseLost('Beat renewal failed')
        finally:
            lease.stop()
            try:
                lock.release()
            except Exception:
                # Redis checks the token on release. Never delete a successor's lock.
                logger.warning('Could not release Beat lease, leaving it to expire')
            connections.close_all()


def install_embedded_beat(app: Celery) -> EmbeddedBeat:
    beat = EmbeddedBeat(app)

    @signals.worker_ready.connect(weak=False)
    def start_embedded_beat(**kwargs: object) -> None:
        beat.start()

    @signals.worker_shutting_down.connect(weak=False)
    def stop_scheduling(**kwargs: object) -> None:
        # The signal handler must not wait for the database or broker.
        beat.stop()

    @signals.worker_shutdown.connect(weak=False)
    def release_lease(**kwargs: object) -> None:
        beat.stop(timeout=10)

    return beat
