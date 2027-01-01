"""The embedded worker and the standalone scheduler share one Redis lease."""

import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

from django.core.cache import cache

BEAT_LOCK_KEY = 'beat-distribute-start-lock'
BEAT_LOCK_EXPIRE = 60
BEAT_RENEW_INTERVAL = 20
# Poll the database for schedule changes even when the next task is hours away.
BEAT_MAX_INTERVAL = 5


class BeatLock(Protocol):
    @property
    def id(self) -> str: ...

    def acquire(self, blocking: bool = True) -> bool: ...
    def get_owner_id(self) -> str | None: ...
    def extend(self, expire: int) -> None: ...
    def release(self) -> None: ...


def new_beat_lock() -> BeatLock:
    lock = getattr(cache, 'lock', None)
    if lock is None:
        raise RuntimeError('Beat requires a cache supporting distributed locks')
    return lock(BEAT_LOCK_KEY, expire=BEAT_LOCK_EXPIRE, auto_renewal=False)


class BeatLeaseLost(RuntimeError):
    pass


class BeatLease:
    """Renew the leader lease and report loss through ``on_lost``."""

    def __init__(
        self, lock: BeatLock, on_lost: Callable[[], None],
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

    def start_queue_depth_monitor(self) -> None:
        def monitor() -> None:
            # Import the worker app on this thread, keeping the scheduler's current app intact.
            from ops.celery.monitor import watch_queue_depths

            watch_queue_depths(self.stopping)

        threading.Thread(target=monitor, name='queue-depths', daemon=True).start()

    def stop(self) -> None:
        self.stopping.set()
        # A broken Redis connection must not prevent shutdown forever.
        if self.thread.ident is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=5)


def leased_database_scheduler(lease: BeatLease) -> type:
    # Import only after Celery has initialized Django and its task loader.
    from celery import Celery
    from django_celery_beat.models import PeriodicTask
    from django_celery_beat.schedulers import DatabaseScheduler, ModelEntry
    from django_celery_beat.tzcrontab import TzAwareCrontab

    class JobCrontab(TzAwareCrontab):
        def to_local(self, dt: datetime) -> datetime:
            # TzAwareCrontab already converted the cursor to the plan zone. Celery's
            # default would convert it again to the server zone with UTC disabled.
            return dt

    class JobScheduleEntry(ModelEntry):
        def __init__(self, model: PeriodicTask, app: Celery | None = None) -> None:
            super().__init__(model, app=app)
            if self.task == 'ops.tasks.run_ops_job' and model.crontab is not None:
                cron = model.crontab
                self.schedule = JobCrontab(
                    minute=cron.minute, hour=cron.hour, day_of_week=cron.day_of_week,
                    day_of_month=cron.day_of_month, month_of_year=cron.month_of_year,
                    tz=cron.timezone, app=app,
                )

    class LeasedDatabaseScheduler(DatabaseScheduler):
        Entry = JobScheduleEntry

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
