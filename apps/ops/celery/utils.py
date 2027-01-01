# -*- coding: utf-8 -*-
#
import json
import os
import re
import socket
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import redis
from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.utils import OperationalError, ProgrammingError
from django.utils.timezone import get_current_timezone
from django.utils.translation import gettext
from django_celery_beat.models import (
    CrontabSchedule, IntervalSchedule, PeriodicTask, PeriodicTasks,
)

from common.beat import new_beat_lock
from common.utils import get_logger
from common.utils.lock import AcquireFailed, DistributedLock
from common.utils.timezone import local_now

logger = get_logger(__name__)

PERIODIC_TASK_SYNC_LOCK_NAME = 'ops:celery_periodic_task_sync'
PERIODIC_TASK_SYNC_LOCK_EXPIRE = 30
PERIODIC_TASK_SYNC_LOCK_TIMEOUT = 30
CELERY_APP_READY_CACHE_KEY_PREFIX = 'CELERY_APP_READY'
LATEST_WORKER_VERSION_CACHE_KEY = 'ops:celery_latest_worker_version'
LATEST_WORKER_VERSION_CACHE_TTL = 900
# Each alive worker refreshes its own heartbeat; an entry not refreshed within
# this window is treated as an offline worker so a rollback can take over.
WORKER_VERSION_HEARTBEAT_TTL = 180
WORKER_VERSION_HEARTBEAT_INTERVAL = 60
WORKER_VERSION_LOCK_NAME = 'ops:celery_worker_version'
WORKER_VERSION_LOCK_EXPIRE = 5
WORKER_VERSION_LOCK_TIMEOUT = 5
WORKER_VERSION_LOCK_ACQUIRE_ATTEMPTS = 2
_VERSION_RE = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)(?:-(.+))?$')
_PRERELEASE_PREFIXES = frozenset({'alpha', 'a', 'beta', 'b', 'rc', 'dev', 'pre'})
_VERSION_TOKEN_RE = re.compile(r'\d+|[a-zA-Z]+')


def get_app_ready_cache_key(version: str | None = None) -> str:
    return f'{CELERY_APP_READY_CACHE_KEY_PREFIX}:{version or settings.VERSION}'


def _parse_version(
    version: str,
) -> tuple[tuple[int, int, int], bool, tuple[tuple[int, int, str], ...]] | None:
    base = version.strip().split('+', 1)[0]
    match = _VERSION_RE.match(base)
    if not match:
        return None
    major, minor, patch, suffix = match.groups()
    core = (int(major), int(minor), int(patch))
    if not suffix:
        return (core, False, ())
    raw_tokens = _VERSION_TOKEN_RE.findall(suffix)
    first_alpha = next((tok.lower() for tok in raw_tokens if tok.isalpha()), '')
    is_prerelease = first_alpha in _PRERELEASE_PREFIXES
    tokens = tuple(
        (0, int(tok), '') if tok.isdigit() else (1, 0, tok.lower())
        for tok in raw_tokens
    )
    return (core, is_prerelease, tokens)


def is_older_worker_version(current_version: str, latest_version: str | None) -> bool:
    if not latest_version or current_version == latest_version:
        return False
    current_parsed = _parse_version(current_version)
    latest_parsed = _parse_version(latest_version)
    if current_parsed is None or latest_parsed is None:
        return False
    current_core, current_pre, current_tokens = current_parsed
    latest_core, latest_pre, latest_tokens = latest_parsed
    if current_core != latest_core:
        return current_core < latest_core
    if current_pre != latest_pre:
        return current_pre
    if current_pre and latest_pre:
        return current_tokens < latest_tokens
    return False


def _now_ts() -> float:
    return time.time()


def get_worker_id() -> str:
    return f'{socket.gethostname()}:{os.getpid()}'


def _prune_worker_version_heartbeats(
    data: Any, now: float,
) -> dict[str, dict[str, Any]]:
    if isinstance(data, str):
        # High-water mark written by a previous release; keep honouring it
        # until its cache TTL expires.
        return {'legacy': {'version': data, 'updated_at': now}}
    if not isinstance(data, dict):
        return {}
    cutoff = now - WORKER_VERSION_HEARTBEAT_TTL
    heartbeats: dict[str, dict[str, Any]] = {}
    for worker_id, entry in data.items():
        if not isinstance(entry, dict):
            continue
        version = entry.get('version')
        updated_at = entry.get('updated_at')
        if not isinstance(version, str) or not isinstance(updated_at, (int, float)):
            continue
        if updated_at < cutoff:
            continue
        heartbeats[worker_id] = entry
    return heartbeats


def get_worker_version_heartbeats(now: float | None = None) -> dict[str, dict[str, Any]]:
    data = cache.get(LATEST_WORKER_VERSION_CACHE_KEY)
    return _prune_worker_version_heartbeats(data, _now_ts() if now is None else now)


def _latest_alive_version(heartbeats: Mapping[str, Mapping[str, Any]]) -> str | None:
    latest: str | None = None
    latest_parsed = False
    for entry in heartbeats.values():
        version = entry.get('version')
        if not isinstance(version, str):
            continue
        is_parsed = _parse_version(version) is not None
        if latest is None:
            latest = version
            latest_parsed = is_parsed
            continue
        if is_parsed and not latest_parsed:
            latest = version
            latest_parsed = True
        elif is_parsed and is_older_worker_version(latest, version):
            latest = version
    return latest


def get_latest_worker_version(now: float | None = None) -> str | None:
    """Return the newest version among workers with a live heartbeat."""
    return _latest_alive_version(get_worker_version_heartbeats(now))


def record_worker_version(
    version: str | None = None, worker_id: str | None = None,
) -> bool:
    """Record (or refresh) this worker's version heartbeat.

    Returns ``True`` only after this worker's heartbeat has been persisted and
    this worker is at least as new as every worker with a live heartbeat.
    Returns ``False`` when a newer worker version is still alive, or when the
    heartbeat could not be written. A worker whose heartbeat is no longer
    refreshed expires, so an old worker may take over again after all newer
    workers went offline.
    """
    current = version or settings.VERSION
    wid = worker_id or get_worker_id()
    now = _now_ts()
    if is_older_worker_version(current, get_latest_worker_version(now)):
        return False

    lock = DistributedLock(WORKER_VERSION_LOCK_NAME, expire=WORKER_VERSION_LOCK_EXPIRE)
    acquired = False
    for _ in range(WORKER_VERSION_LOCK_ACQUIRE_ATTEMPTS):
        if lock.acquire(blocking=True, timeout=WORKER_VERSION_LOCK_TIMEOUT):
            acquired = True
            break
        if is_older_worker_version(current, get_latest_worker_version()):
            return False
    if not acquired:
        # Do not report success without a persisted heartbeat: an older worker
        # could otherwise record its version and delete this worker's tasks.
        return False
    try:
        now = _now_ts()
        heartbeats = get_worker_version_heartbeats(now)
        if is_older_worker_version(current, _latest_alive_version(heartbeats)):
            return False
        heartbeats[wid] = {'version': current, 'updated_at': now}
        cache.set(LATEST_WORKER_VERSION_CACHE_KEY, heartbeats, LATEST_WORKER_VERSION_CACHE_TTL)
        return True
    finally:
        lock.release()


def clear_worker_version_heartbeat(worker_id: str | None = None) -> None:
    """Drop this worker's heartbeat so a rollback does not wait for its TTL."""
    wid = worker_id or get_worker_id()
    lock = DistributedLock(WORKER_VERSION_LOCK_NAME, expire=WORKER_VERSION_LOCK_EXPIRE)
    if not lock.acquire(blocking=True, timeout=WORKER_VERSION_LOCK_TIMEOUT):
        return
    try:
        data = cache.get(LATEST_WORKER_VERSION_CACHE_KEY)
        if not isinstance(data, dict):
            return
        heartbeats = _prune_worker_version_heartbeats(data, _now_ts())
        heartbeats.pop(wid, None)
        if heartbeats:
            cache.set(LATEST_WORKER_VERSION_CACHE_KEY, heartbeats, LATEST_WORKER_VERSION_CACHE_TTL)
        else:
            cache.delete(LATEST_WORKER_VERSION_CACHE_KEY)
    finally:
        lock.release()


def is_stale_worker_version(version: str | None = None) -> bool:
    current = version or settings.VERSION
    return is_older_worker_version(current, get_latest_worker_version())


@contextmanager
def _periodic_task_sync_lock() -> Iterator[None]:
    # Inside an enclosing SQL transaction (e.g. ATOMIC_REQUESTS=True), rely on
    # the database row lock on PeriodicTasks(ident=1) so the lock is held until
    # commit/rollback and cannot invert against Redis locks.
    if connection.in_atomic_block:
        yield
        return

    lock = DistributedLock(
        PERIODIC_TASK_SYNC_LOCK_NAME,
        expire=PERIODIC_TASK_SYNC_LOCK_EXPIRE,
    )
    if not lock.acquire(blocking=True, timeout=PERIODIC_TASK_SYNC_LOCK_TIMEOUT):
        raise AcquireFailed(
            f'Failed to acquire distributed lock {PERIODIC_TASK_SYNC_LOCK_NAME} '
            f'within {PERIODIC_TASK_SYNC_LOCK_TIMEOUT}s'
        )
    try:
        yield
    finally:
        lock.release()


def _lock_periodic_tasks_row() -> None:
    if not connection.features.has_select_for_update:
        return
    # Ensure ident=1 exists without taking a prior gap lock (InnoDB gap-lock +
    # insert-intention deadlock) or a duplicate-key S lock (InnoDB INSERT IGNORE
    # S-to-X upgrade deadlock), then lock the row via current read.
    if not PeriodicTasks.objects.filter(ident=1).exists():
        if connection.features.supports_update_conflicts:
            unique_fields = (
                ['ident']
                if connection.features.supports_update_conflicts_with_target
                else None
            )
            PeriodicTasks.objects.bulk_create(
                [PeriodicTasks(ident=1, last_update=local_now())],
                update_conflicts=True,
                update_fields=['last_update'],
                unique_fields=unique_fields,
            )
        else:
            PeriodicTasks.objects.bulk_create(
                [PeriodicTasks(ident=1, last_update=local_now())],
                ignore_conflicts=True,
            )
    PeriodicTasks.objects.select_for_update().filter(ident=1).exists()


def _upsert_periodic_task(
    name: str,
    detail: Mapping[str, Any],
) -> tuple[PeriodicTask, bool] | None:
    logger.info(gettext('Checking periodic task: %(name)s.'), {'name': name})
    interval = None
    crontab = None
    last_run_at = None

    interval_seconds = detail.get('interval')
    crontab_expr = detail.get('crontab')
    if isinstance(interval_seconds, int) and not isinstance(interval_seconds, bool) and interval_seconds > 0:
        interval_kwargs = {
            'every': interval_seconds,
            'period': IntervalSchedule.SECONDS,
        }
        # 不能使用 get_or_create，因为可能会有多个
        interval_qs = IntervalSchedule.objects.filter(**interval_kwargs)
        if connection.features.has_select_for_update:
            interval_qs = interval_qs.select_for_update()
        interval = interval_qs.first()
        if interval is None:
            interval = IntervalSchedule.objects.create(**interval_kwargs)
        last_run_at = local_now()
        logger.info(gettext('Schedule: every %(seconds)s seconds.'), {'seconds': interval_seconds})
    elif isinstance(crontab_expr, str):
        try:
            minute, hour, day, month, week = crontab_expr.split()
        except ValueError:
            logger.error(gettext(
                'Skipped periodic task %(name)s: the cron expression must contain five fields.'
            ), {'name': name})
            return None
        crontab_kwargs = {
            'minute': minute,
            'hour': hour,
            'day_of_week': week,
            'day_of_month': day,
            'month_of_year': month,
            'timezone': get_current_timezone(),
        }
        crontab_qs = CrontabSchedule.objects.filter(**crontab_kwargs)
        if connection.features.has_select_for_update:
            crontab_qs = crontab_qs.select_for_update()
        crontab = crontab_qs.first()
        if crontab is None:
            crontab = CrontabSchedule.objects.create(**crontab_kwargs)
        logger.info(gettext('Schedule (cron): %(cron)s; time zone: %(timezone)s.'), {
            'cron': crontab_expr, 'timezone': str(get_current_timezone()),
        })
    else:
        logger.warning(gettext(
            'Skipped periodic task %(name)s: no valid interval or cron expression is configured.'
        ), {'name': name})
        return None

    defaults: dict[str, Any] = {
        'interval': interval,
        'crontab': crontab,
        'name': name,
        'task': detail['task'],
        'args': json.dumps(detail.get('args', [])),
        'kwargs': json.dumps(detail.get('kwargs', {})),
        'description': detail.get('description') or '',
    }
    existing_qs = PeriodicTask.objects.filter(name=name)
    if connection.features.has_select_for_update:
        existing_qs = existing_qs.select_for_update()
    existing_schedule = existing_qs.values_list('interval_id', 'crontab_id', 'enabled').first()
    target_interval_id = interval.pk if interval is not None else None
    target_crontab_id = crontab.pk if crontab is not None else None
    # A resumed task must not catch up on runs missed while it was disabled.
    if existing_schedule != (target_interval_id, target_crontab_id, True):
        defaults['last_run_at'] = last_run_at

    enabled = detail.get('enabled')
    if enabled is not None:
        defaults['enabled'] = enabled

    task = PeriodicTask.objects.update_or_create(
        defaults=defaults, name=name,
    )
    instance, created = task
    if created:
        message = gettext('Created periodic task %(name)s; enabled: %(enabled)s.')
    else:
        message = gettext('Updated periodic task %(name)s; enabled: %(enabled)s.')
    logger.info(message, {
        'name': name,
        'enabled': gettext('Yes') if instance.enabled else gettext('No'),
    })
    return task


def create_or_update_celery_periodic_tasks(
    tasks: Mapping[str, Mapping[str, Any]],
) -> tuple[PeriodicTask, bool] | None:
    """Create or update one or more Celery Beat periodic tasks.

    :param tasks: {
        'add-every-monday-morning': {
            'task': 'tasks.add' # A registered celery task,
            'interval': 30,
            'crontab': "30 7 * * *",
            'args': (16, 16),
            'kwargs': {},
            'enabled': False,
            'description': ''
        },
    }
    :return: ``(PeriodicTask, created)`` for the last created or updated task,
        or ``None`` if no task was created or updated.
    """
    if not tasks:
        return None

    with _periodic_task_sync_lock():
        try:
            with transaction.atomic():
                IntervalSchedule.objects.all().count()
        except (ProgrammingError, OperationalError):
            first_name = next(iter(tasks))
            logger.warning(gettext(
                'Skipped periodic task %(name)s: the scheduling database is unavailable.'
            ), {'name': first_name})
            return None

        last_result: tuple[PeriodicTask, bool] | None = None
        with transaction.atomic():
            _lock_periodic_tasks_row()
            # Todo: check task valid, task and callback must be a celery task
            for name, detail in tasks.items():
                result = _upsert_periodic_task(name, detail)
                if result is not None:
                    last_result = result
            if last_result is not None:
                PeriodicTasks.update_changed()

        return last_result


def disable_celery_periodic_task(task_name: str) -> int:
    with transaction.atomic():
        _lock_periodic_tasks_row()
        count = PeriodicTask.objects.filter(name=task_name).update(enabled=False)
        if count:
            PeriodicTasks.update_changed()
        return count


def delete_celery_periodic_task(task_name: str) -> None:
    with transaction.atomic():
        _lock_periodic_tasks_row()
        deleted, _ = PeriodicTask.objects.filter(name=task_name).delete()
        if deleted:
            PeriodicTasks.update_changed()


def delete_celery_periodic_task_if_task_matches(task_id: int, expected_task: str) -> bool:
    with transaction.atomic():
        _lock_periodic_tasks_row()
        deleted, _ = PeriodicTask.objects.filter(pk=task_id, task=expected_task).delete()
        if deleted:
            PeriodicTasks.update_changed()
        return deleted > 0


def get_celery_periodic_task(task_name):
    from django_celery_beat.models import PeriodicTask
    task = PeriodicTask.objects.filter(name=task_name).first()
    return task


def get_celery_task_log_path(task_id):
    from ops.utils import get_task_log_path
    return get_task_log_path(settings.CELERY_LOG_DIR, task_id)


def get_celery_status() -> bool:
    from . import app
    replies = app.control.inspect().active_queues() or {}
    active = {
        queue['name'] for subscribed in replies.values() if isinstance(subscribed, list)
        for queue in subscribed if isinstance(queue, dict) and isinstance(queue.get('name'), str)
    }
    missing = {'celery', 'ansible', 'notifications'} - active
    if missing:
        logger.error('No active Celery consumers for queues: %s', sorted(missing))
    return not missing


def get_beat_status() -> bool:
    # Check the same Redis database and Sentinel/TLS configuration as the scheduler.
    try:
        return bool(new_beat_lock().get_owner_id())
    except redis.RedisError:
        return False
