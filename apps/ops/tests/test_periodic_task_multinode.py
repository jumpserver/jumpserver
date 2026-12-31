import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from celery.exceptions import Retry
from celery.signals import worker_shutdown
from django.core.cache import cache
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from django_celery_beat.models import CrontabSchedule, IntervalSchedule, PeriodicTask, PeriodicTasks

from common.utils.lock import AcquireFailed, DistributedLock
from ops.celery import app as celery_app
from ops.celery import heatbeat
from ops.celery.decorator import after_app_shutdown_clean_periodic
from ops.celery.signal_handler import on_app_ready, startup_tasks_dispatched
from ops.celery.utils import (
    LATEST_WORKER_VERSION_CACHE_KEY,
    LATEST_WORKER_VERSION_CACHE_TTL,
    PERIODIC_TASK_SYNC_LOCK_EXPIRE,
    PERIODIC_TASK_SYNC_LOCK_NAME,
    PERIODIC_TASK_SYNC_LOCK_TIMEOUT,
    WORKER_VERSION_HEARTBEAT_INTERVAL,
    WORKER_VERSION_HEARTBEAT_TTL,
    WORKER_VERSION_LOCK_NAME,
    _lock_periodic_tasks_row,
    create_or_update_celery_periodic_tasks,
    delete_celery_periodic_task_if_task_matches,
    get_app_ready_cache_key,
    get_latest_worker_version,
    get_worker_version_heartbeats,
    is_older_worker_version,
    record_worker_version,
)
from ops.models import CeleryTask
from ops.signal_handlers import (
    SYNC_REGISTERED_TASKS_CACHE_KEY,
    SYNC_REGISTERED_TASKS_LOCK_NAME,
    sync_registered_tasks,
)
from ops.tasks import (
    CLEAN_CELERY_PERIODIC_TASKS_LOCK_NAME,
    CREATE_OR_UPDATE_REGISTERED_PERIODIC_TASKS_LOCK_NAME,
    STALE_WORKER_MAX_RETRIES,
    STALE_WORKER_RETRY_COUNTDOWN,
    clean_celery_periodic_tasks,
    create_or_update_registered_periodic_tasks,
)


def _cleanup_ops_caches() -> None:
    cache.delete_many([SYNC_REGISTERED_TASKS_CACHE_KEY, LATEST_WORKER_VERSION_CACHE_KEY])


class PeriodicTaskMultiNodeTests(TestCase):
    def setUp(self) -> None:
        _cleanup_ops_caches()
        self.addCleanup(_cleanup_ops_caches)
        heatbeat._owns_default_celery_queue = False
        heatbeat._last_worker_version_heartbeat_at = None
        from ops.celery import signal_handler
        signal_handler._startup_tasks_dispatched = False

    def test_worker_shutdown_does_not_delete_shared_periodic_tasks(self) -> None:
        with patch('ops.celery.decorator._after_app_shutdown_clean_periodic_tasks', []):
            @after_app_shutdown_clean_periodic
            def sample_shutdown_task() -> None:
                return None

            task_name = f'{sample_shutdown_task.__module__}.{sample_shutdown_task.__name__}'
            interval = IntervalSchedule.objects.create(every=60, period=IntervalSchedule.SECONDS)
            PeriodicTask.objects.create(name=task_name, task=task_name, interval=interval)

            worker_shutdown.send(sender=Mock(hostname='worker1@localhost'))

            self.assertTrue(PeriodicTask.objects.filter(name=task_name).exists())

    def test_on_app_ready_debounces_same_version_and_triggers_on_version_upgrade(self) -> None:
        v1 = 'v5.2.0-test-ready-1'
        v2 = 'v5.2.1-test-ready-2'
        keys = [get_app_ready_cache_key(v1), get_app_ready_cache_key(v2)]
        cache.delete_many(keys)
        self.addCleanup(cache.delete_many, keys)

        interval = IntervalSchedule.objects.create(every=60, period=IntervalSchedule.SECONDS)
        PeriodicTask.objects.create(
            name='ops.tests.startup_disabled',
            task='ops.tests.startup_disabled',
            interval=interval,
            enabled=False,
        )
        PeriodicTask.objects.create(
            name='ops.tests.startup_mixed_disabled',
            task='ops.tests.startup_mixed',
            interval=interval,
            enabled=False,
        )
        PeriodicTask.objects.create(
            name='ops.tests.startup_mixed_enabled',
            task='ops.tests.startup_mixed',
            interval=interval,
            enabled=True,
        )

        startup_tasks = [
            'ops.tests.startup_enabled',
            'ops.tests.startup_disabled',
            'ops.tests.startup_mixed',
        ]
        with (
            patch('ops.celery.signal_handler.get_after_app_ready_tasks', return_value=startup_tasks),
            patch('ops.celery.signal_handler.subtask') as mock_subtask,
        ):
            with override_settings(VERSION=v1):
                on_app_ready()
                on_app_ready()

            self.assertEqual(mock_subtask.call_count, 2)
            self.assertEqual(
                [call.args[0] for call in mock_subtask.call_args_list],
                ['ops.tests.startup_enabled', 'ops.tests.startup_mixed'],
            )
            self.assertEqual(mock_subtask.return_value.delay.call_count, 2)

            with override_settings(VERSION=v2):
                on_app_ready()
                on_app_ready()

            self.assertEqual(mock_subtask.call_count, 4)
            self.assertEqual(mock_subtask.return_value.delay.call_count, 4)

    def test_on_app_ready_ignores_non_default_queue_workers(self) -> None:
        version = 'v5.2.2-queue-test'
        cache_key = get_app_ready_cache_key(version)
        cache.delete(cache_key)
        self.addCleanup(cache.delete, cache_key)

        ansible_sender = SimpleNamespace(
            task_consumer=SimpleNamespace(queues=[SimpleNamespace(name='ansible')]),
        )
        notifications_sender = SimpleNamespace(
            task_consumer=SimpleNamespace(queues=[SimpleNamespace(name='notifications')]),
        )
        default_sender = SimpleNamespace(
            task_consumer=SimpleNamespace(
                queues=[SimpleNamespace(name='celery'), SimpleNamespace(name='notifications')],
            ),
        )

        with (
            override_settings(VERSION=version),
            patch('ops.celery.signal_handler.get_after_app_ready_tasks', return_value=['ops.tests.boot']),
            patch('ops.celery.signal_handler.subtask') as mock_subtask,
        ):
            on_app_ready(sender=ansible_sender)
            on_app_ready(sender=notifications_sender)
            mock_subtask.assert_not_called()
            self.assertIsNone(cache.get(cache_key))

            on_app_ready(sender=default_sender)
            mock_subtask.assert_called_once_with('ops.tests.boot')

    def test_on_app_ready_clears_cache_key_when_dispatch_fails(self) -> None:
        version = 'v5.2.3-fail-test'
        cache_key = get_app_ready_cache_key(version)
        cache.delete(cache_key)
        self.addCleanup(cache.delete, cache_key)

        with (
            override_settings(VERSION=version),
            patch('ops.celery.signal_handler.get_after_app_ready_tasks', return_value=['ops.tests.boot']),
            patch('ops.celery.signal_handler.subtask') as mock_subtask,
        ):
            mock_subtask.return_value.delay.side_effect = [RuntimeError('broker down'), None]
            with self.assertRaises(RuntimeError):
                on_app_ready()
            self.assertIsNone(cache.get(cache_key))

            on_app_ready()
            self.assertEqual(mock_subtask.return_value.delay.call_count, 2)
            self.assertEqual(cache.get(cache_key), 1)

    def test_on_app_ready_preserves_original_error_when_cache_cleanup_also_fails(self) -> None:
        version = 'v5.2.4-redis-fail-test'
        cache_key = get_app_ready_cache_key(version)
        cache.delete(cache_key)
        self.addCleanup(cache.delete, cache_key)

        with (
            override_settings(VERSION=version),
            patch('ops.celery.signal_handler.get_after_app_ready_tasks', return_value=['ops.tests.boot']),
            patch('ops.celery.signal_handler.subtask') as mock_subtask,
            patch('ops.celery.signal_handler.cache.delete', side_effect=ConnectionError('redis down')),
        ):
            mock_subtask.return_value.delay.side_effect = RuntimeError('broker down')
            with self.assertRaisesRegex(RuntimeError, 'broker down'):
                on_app_ready()

    def test_on_app_ready_skips_stale_worker_version(self) -> None:
        v_old = 'v5.2.0'
        v_new = 'v5.2.1'
        keys = [get_app_ready_cache_key(v_old), get_app_ready_cache_key(v_new)]
        cache.delete_many(keys)
        self.addCleanup(cache.delete_many, keys)

        record_worker_version(v_new)
        with (
            override_settings(VERSION=v_old),
            patch('ops.celery.signal_handler.get_after_app_ready_tasks', return_value=['ops.tests.boot']),
            patch('ops.celery.signal_handler.subtask') as mock_subtask,
        ):
            on_app_ready()
            mock_subtask.assert_not_called()
            self.assertIsNone(cache.get(get_app_ready_cache_key(v_old)))

    def test_sync_registered_tasks_deduplicates_signature_and_existing_duplicates(self) -> None:
        CeleryTask.objects.all().delete()
        CeleryTask.objects.create(name='ops.tests.obsolete')
        older_publish = timezone.now() - timedelta(hours=1)
        newer_publish = timezone.now()
        CeleryTask.objects.create(name='ops.tests.a', date_last_publish=older_publish)
        newest = CeleryTask.objects.create(name='ops.tests.a', date_last_publish=newer_publish)

        tasks_v1 = {'ops.tests.a': object(), 'ops.tests.b': object()}
        with patch.object(celery_app, 'tasks', tasks_v1):
            sync_registered_tasks()
            self.assertEqual(CeleryTask.objects.count(), 2)
            self.assertEqual(
                set(CeleryTask.objects.values_list('name', flat=True)),
                {'ops.tests.a', 'ops.tests.b'},
            )
            self.assertEqual(CeleryTask.objects.get(name='ops.tests.a').id, newest.id)

            with self.assertNumQueries(0):
                sync_registered_tasks()

    def test_sync_registered_tasks_stale_version_does_not_delete_newer_tasks(self) -> None:
        CeleryTask.objects.all().delete()
        tasks_v2 = {'ops.tests.shared': object(), 'ops.tests.new_v2': object()}
        tasks_v1 = {'ops.tests.shared': object(), 'ops.tests.old_v1': object()}

        with override_settings(VERSION='v5.2.1'), patch.object(celery_app, 'tasks', tasks_v2):
            sync_registered_tasks()
        v2_sig = cache.get(SYNC_REGISTERED_TASKS_CACHE_KEY)
        self.assertIsNotNone(v2_sig)

        with override_settings(VERSION='v5.2.0'), patch.object(celery_app, 'tasks', tasks_v1):
            sync_registered_tasks()

        self.assertEqual(
            set(CeleryTask.objects.values_list('name', flat=True)),
            {'ops.tests.shared', 'ops.tests.new_v2'},
        )
        self.assertEqual(cache.get(SYNC_REGISTERED_TASKS_CACHE_KEY), v2_sig)

    def test_newer_worker_still_alive_after_version_cache_ttl_keeps_newer_tasks(self) -> None:
        CeleryTask.objects.all().delete()
        tasks_v2 = {'ops.tests.shared': object(), 'ops.tests.new_v2': object()}
        tasks_v1 = {'ops.tests.shared': object(), 'ops.tests.old_v1': object()}
        now = 1000.0

        with (
            override_settings(VERSION='v5.2.1'),
            patch('ops.celery.utils._now_ts', side_effect=lambda: now),
            patch('ops.celery.utils.get_worker_id', return_value='new-worker-1'),
            patch.object(celery_app, 'tasks', tasks_v2),
        ):
            sync_registered_tasks()

        # The 900s high-water-mark cache key would have expired by now, but the
        # newer worker is still online and keeps refreshing its heartbeat.
        now += 1000
        with patch('ops.celery.utils._now_ts', side_effect=lambda: now):
            self.assertTrue(record_worker_version('v5.2.1', worker_id='new-worker-1'))

        # An old worker restarts while the newer worker is still online.
        with (
            override_settings(VERSION='v5.2.0'),
            patch('ops.celery.utils._now_ts', side_effect=lambda: now),
            patch('ops.celery.utils.get_worker_id', return_value='old-worker-1'),
            patch.object(celery_app, 'tasks', tasks_v1),
        ):
            sync_registered_tasks()

        self.assertEqual(
            set(CeleryTask.objects.values_list('name', flat=True)),
            {'ops.tests.shared', 'ops.tests.new_v2'},
        )
        self.assertNotIn('old-worker-1', get_worker_version_heartbeats(now))

    def test_old_worker_takes_over_after_all_newer_workers_go_offline(self) -> None:
        CeleryTask.objects.all().delete()
        tasks_v2 = {'ops.tests.shared': object(), 'ops.tests.new_v2': object()}
        tasks_v1 = {'ops.tests.shared': object(), 'ops.tests.old_v1': object()}
        now = 1000.0

        with (
            override_settings(VERSION='v5.2.1'),
            patch('ops.celery.utils._now_ts', side_effect=lambda: now),
            patch('ops.celery.utils.get_worker_id', return_value='new-worker-1'),
            patch.object(celery_app, 'tasks', tasks_v2),
        ):
            sync_registered_tasks()

        # The newer worker is gone and its heartbeat expires.
        now += WORKER_VERSION_HEARTBEAT_TTL + 1
        with (
            override_settings(VERSION='v5.2.0'),
            patch('ops.celery.utils._now_ts', side_effect=lambda: now),
            patch('ops.celery.utils.get_worker_id', return_value='old-worker-1'),
            patch.object(celery_app, 'tasks', tasks_v1),
        ):
            sync_registered_tasks()

        self.assertEqual(
            set(CeleryTask.objects.values_list('name', flat=True)),
            {'ops.tests.shared', 'ops.tests.old_v1'},
        )

    def test_graceful_shutdown_clears_version_heartbeat_for_rollback(self) -> None:
        now = 1000.0
        with patch('ops.celery.utils._now_ts', side_effect=lambda: now):
            record_worker_version('v5.2.1', worker_id='graceful-new-worker')
            record_worker_version('v5.2.1', worker_id='remaining-new-worker')

        with (
            patch('ops.celery.utils._now_ts', side_effect=lambda: now),
            patch('ops.celery.utils.get_worker_id', return_value='graceful-new-worker'),
        ):
            worker_shutdown.send(sender=Mock(hostname='worker1@localhost'))

        heartbeats = get_worker_version_heartbeats(now)
        self.assertNotIn('graceful-new-worker', heartbeats)
        self.assertIn('remaining-new-worker', heartbeats)
        self.assertTrue(is_older_worker_version('v5.2.0', get_latest_worker_version(now)))

        with (
            patch('ops.celery.utils._now_ts', side_effect=lambda: now),
            patch('ops.celery.utils.get_worker_id', return_value='remaining-new-worker'),
        ):
            worker_shutdown.send(sender=Mock(hostname='worker2@localhost'))
        self.assertEqual(get_worker_version_heartbeats(now), {})
        with patch('ops.celery.utils._now_ts', side_effect=lambda: now):
            self.assertTrue(record_worker_version('v5.2.0', worker_id='old-worker-1'))

    def test_heartbeat_signal_refreshes_version_heartbeat_beyond_ttl(self) -> None:
        now = 1000.0
        monotonic = 5.0
        heartbeat_file = Path('/tmp/worker_heartbeat_worker')
        self.addCleanup(heartbeat_file.unlink, missing_ok=True)
        with patch('ops.celery.utils._now_ts', side_effect=lambda: now):
            self.assertTrue(record_worker_version('v5.2.1', worker_id='heartbeat-worker'))

        sender = SimpleNamespace(eventer=SimpleNamespace(hostname='worker@localhost'))
        with (
            override_settings(VERSION='v5.2.1'),
            patch('ops.celery.utils._now_ts', side_effect=lambda: now),
            patch('ops.celery.utils.get_worker_id', return_value='heartbeat-worker'),
            patch.object(heatbeat, '_last_worker_version_heartbeat_at', None),
            patch.object(heatbeat.time, 'monotonic', side_effect=lambda: monotonic),
        ):
            step = WORKER_VERSION_HEARTBEAT_INTERVAL + 1
            while now - 1000.0 <= LATEST_WORKER_VERSION_CACHE_TTL:
                now += step
                monotonic += step
                heatbeat.heartbeat(sender=sender)

        heartbeats = get_worker_version_heartbeats(now)
        self.assertIn('heartbeat-worker', heartbeats)
        self.assertEqual(heartbeats['heartbeat-worker']['version'], 'v5.2.1')
        self.assertEqual(heartbeats['heartbeat-worker']['updated_at'], now)
        self.assertTrue(is_older_worker_version('v5.2.0', get_latest_worker_version(now)))

    def test_heartbeat_refresh_retries_on_next_tick_after_failure_and_low_monotonic(self) -> None:
        monotonic = 5.0
        with (
            patch.object(heatbeat, '_last_worker_version_heartbeat_at', None),
            patch.object(heatbeat.time, 'monotonic', side_effect=lambda: monotonic),
            patch(
                'ops.celery.heatbeat.record_worker_version',
                side_effect=[RuntimeError('redis down'), True],
            ) as mock_record,
        ):
            heatbeat._refresh_worker_version_heartbeat()
            self.assertEqual(mock_record.call_count, 1)
            self.assertIsNone(heatbeat._last_worker_version_heartbeat_at)

            # Next 10s heartbeat tick retries immediately instead of waiting 60s.
            monotonic += 10.0
            heatbeat._refresh_worker_version_heartbeat()
            self.assertEqual(mock_record.call_count, 2)
            self.assertEqual(heatbeat._last_worker_version_heartbeat_at, 15.0)

            # Subsequent tick within the interval is throttled.
            monotonic += 10.0
            heatbeat._refresh_worker_version_heartbeat()
            self.assertEqual(mock_record.call_count, 2)

    def test_worker_ready_registers_version_heartbeat_immediately(self) -> None:
        now = 2000.0
        ready_file = Path('/tmp/worker_ready_ansible')
        self.addCleanup(ready_file.unlink, missing_ok=True)
        sender = SimpleNamespace(
            hostname='ansible@localhost',
            task_consumer=SimpleNamespace(queues=[SimpleNamespace(name='ansible')]),
        )
        with (
            override_settings(VERSION='v5.2.1'),
            patch('ops.celery.utils._now_ts', side_effect=lambda: now),
            patch('ops.celery.utils.get_worker_id', return_value='ansible-worker'),
            patch.object(heatbeat, '_last_worker_version_heartbeat_at', None),
            patch.object(heatbeat.time, 'monotonic', return_value=5.0),
        ):
            heatbeat.worker_ready(sender=sender)

        heartbeats = get_worker_version_heartbeats(now)
        self.assertIn('ansible-worker', heartbeats)
        self.assertEqual(heartbeats['ansible-worker']['version'], 'v5.2.1')
        self.assertEqual(heartbeats['ansible-worker']['updated_at'], now)

    def test_non_semver_worker_version_does_not_shadow_semver_version(self) -> None:
        now = 3000.0
        cache.set(
            LATEST_WORKER_VERSION_CACHE_KEY,
            {
                'dev-worker': {'version': 'dev', 'updated_at': now},
                'release-worker': {'version': 'v5.2.1', 'updated_at': now},
            },
            LATEST_WORKER_VERSION_CACHE_TTL,
        )
        self.assertEqual(get_latest_worker_version(now), 'v5.2.1')
        with patch('ops.celery.utils._now_ts', side_effect=lambda: now):
            self.assertFalse(record_worker_version('v5.2.0', worker_id='old-worker'))

    def test_create_or_update_celery_periodic_tasks_handles_multi_key_invalid_intervals_and_last_run_at(self) -> None:
        self.assertIsNone(create_or_update_celery_periodic_tasks({}))

        single = create_or_update_celery_periodic_tasks({
            'ops.tests.single': {'task': 'ops.tests.single', 'interval': 45},
        })
        self.assertIsNotNone(single)
        assert single is not None
        self.assertEqual(single[0].name, 'ops.tests.single')
        self.assertTrue(single[1])

        preserved_last_run = timezone.now() - timedelta(hours=3)
        PeriodicTask.objects.filter(pk=single[0].pk).update(last_run_at=preserved_last_run)

        same_schedule = create_or_update_celery_periodic_tasks({
            'ops.tests.single': {'task': 'ops.tests.single', 'interval': 45, 'description': 'updated'},
        })
        self.assertIsNotNone(same_schedule)
        assert same_schedule is not None
        self.assertFalse(same_schedule[1])
        self.assertEqual(same_schedule[0].last_run_at, preserved_last_run)

        PeriodicTask.objects.filter(pk=single[0].pk).update(enabled=False)
        resumed = create_or_update_celery_periodic_tasks({
            'ops.tests.single': {'task': 'ops.tests.single', 'interval': 45, 'enabled': True},
        })
        assert resumed is not None
        self.assertTrue(resumed[0].enabled)
        self.assertNotEqual(resumed[0].last_run_at, preserved_last_run)
        PeriodicTask.objects.filter(pk=single[0].pk).update(last_run_at=preserved_last_run)

        changed_schedule = create_or_update_celery_periodic_tasks({
            'ops.tests.single': {'task': 'ops.tests.single', 'interval': 90},
        })
        self.assertIsNotNone(changed_schedule)
        assert changed_schedule is not None
        self.assertFalse(changed_schedule[1])
        self.assertEqual(changed_schedule[0].interval.every, 90)
        self.assertNotEqual(changed_schedule[0].last_run_at, preserved_last_run)

        for bad_interval in (0, -10, True, False):
            with self.subTest(bad_interval=bad_interval):
                self.assertIsNone(create_or_update_celery_periodic_tasks({
                    'ops.tests.bad_interval': {'task': 'ops.tests.bad_interval', 'interval': bad_interval},
                }))
        self.assertFalse(PeriodicTask.objects.filter(name='ops.tests.bad_interval').exists())

        self.assertIsNone(create_or_update_celery_periodic_tasks({
            'ops.tests.invalid_cron': {'task': 'ops.tests.invalid_cron', 'crontab': '* * *'},
        }))

        multi = create_or_update_celery_periodic_tasks({
            'ops.tests.bad_entry': {'task': 'ops.tests.bad_entry', 'crontab': 'invalid'},
            'ops.tests.multi_interval': {'task': 'ops.tests.multi_interval', 'interval': 120},
            'ops.tests.multi_cron': {'task': 'ops.tests.multi_cron', 'crontab': '15 3 * * *'},
        })
        self.assertIsNotNone(multi)
        assert multi is not None
        self.assertEqual(multi[0].name, 'ops.tests.multi_cron')
        self.assertTrue(multi[1])
        self.assertTrue(PeriodicTask.objects.filter(name='ops.tests.multi_interval').exists())
        self.assertTrue(PeriodicTask.objects.filter(name='ops.tests.multi_cron').exists())

    def test_clean_celery_periodic_tasks_respects_lock_and_version_fence(self) -> None:
        interval = IntervalSchedule.objects.create(every=60, period=IntervalSchedule.SECONDS)
        stale_name = 'ops.tests.unregistered_stale_task'
        PeriodicTask.objects.create(name=stale_name, task=stale_name, interval=interval)

        clean_lock = DistributedLock(CLEAN_CELERY_PERIODIC_TASKS_LOCK_NAME, expire=10)
        self.assertTrue(clean_lock.acquire(blocking=False))
        try:
            clean_celery_periodic_tasks()
            self.assertTrue(PeriodicTask.objects.filter(name=stale_name).exists())
        finally:
            clean_lock.release()

        v_new = 'v5.2.1'
        v_new_key = get_app_ready_cache_key(v_new)
        self.addCleanup(cache.delete, v_new_key)
        cache.set(v_new_key, 1, 60)
        record_worker_version(v_new)
        with override_settings(VERSION='v5.2.0'):
            clean_celery_periodic_tasks()
        self.assertTrue(PeriodicTask.objects.filter(name=stale_name).exists())
        self.assertIsNone(cache.get(v_new_key))

        with override_settings(VERSION=v_new):
            clean_celery_periodic_tasks()
        self.assertFalse(PeriodicTask.objects.filter(name=stale_name).exists())

    def test_clean_celery_periodic_tasks_conditional_delete_survives_concurrent_update(self) -> None:
        interval = IntervalSchedule.objects.create(every=60, period=IntervalSchedule.SECONDS)
        pt = PeriodicTask.objects.create(
            name='ops.tests.renamed_periodic',
            task='ops.tests.old_path',
            interval=interval,
        )

        def update_before_delete(task_id: int, expected_task: str) -> bool:
            if task_id == pt.pk:
                PeriodicTask.objects.filter(pk=pt.pk).update(task='ops.tests.new_path')
            return delete_celery_periodic_task_if_task_matches(task_id, expected_task)

        with patch('ops.tasks.delete_celery_periodic_task_if_task_matches', side_effect=update_before_delete):
            clean_celery_periodic_tasks()

        pt.refresh_from_db()
        self.assertEqual(pt.task, 'ops.tests.new_path')

    def test_create_or_update_registered_periodic_tasks_respects_lock_and_version_fence(self) -> None:
        reg_lock = DistributedLock(CREATE_OR_UPDATE_REGISTERED_PERIODIC_TASKS_LOCK_NAME, expire=10)
        self.assertTrue(reg_lock.acquire(blocking=False))
        try:
            with patch('ops.tasks.create_or_update_celery_periodic_tasks') as create_mock:
                create_or_update_registered_periodic_tasks()
                create_mock.assert_not_called()
        finally:
            reg_lock.release()

        v_new = 'v5.2.1'
        v_new_key = get_app_ready_cache_key(v_new)
        self.addCleanup(cache.delete, v_new_key)
        cache.set(v_new_key, 1, 60)
        record_worker_version(v_new)

        with (
            override_settings(VERSION='v5.2.0'),
            patch('ops.tasks.create_or_update_celery_periodic_tasks') as create_mock,
        ):
            create_or_update_registered_periodic_tasks()
            create_mock.assert_not_called()
        self.assertIsNone(cache.get(v_new_key))

        sample_def = {'ops.tests.reg_sample': {'task': 'ops.tests.reg_sample', 'interval': 60}}
        with (
            override_settings(VERSION=v_new),
            patch('ops.tasks.get_register_period_tasks', return_value=[sample_def]),
            patch(
                'ops.tasks.create_or_update_celery_periodic_tasks',
                return_value=(Mock(spec=PeriodicTask), True),
            ) as create_mock,
        ):
            create_or_update_registered_periodic_tasks()
            create_mock.assert_called_once_with(sample_def)

    def test_stale_worker_requeues_startup_periodic_tasks_with_bounded_retries(self) -> None:
        interval = IntervalSchedule.objects.create(every=60, period=IntervalSchedule.SECONDS)
        stale_name = 'ops.tests.stale_retry_task'
        PeriodicTask.objects.create(name=stale_name, task=stale_name, interval=interval)

        v_new = 'v5.2.1'
        v_new_key = get_app_ready_cache_key(v_new)
        self.addCleanup(cache.delete, v_new_key)
        record_worker_version(v_new)

        for task_obj, lock_name in (
            (clean_celery_periodic_tasks, CLEAN_CELERY_PERIODIC_TASKS_LOCK_NAME),
            (
                create_or_update_registered_periodic_tasks,
                CREATE_OR_UPDATE_REGISTERED_PERIODIC_TASKS_LOCK_NAME,
            ),
        ):
            with self.subTest(task=task_obj.name):
                cache.set(v_new_key, 1, 60)
                task_obj.push_request(id='req-stale-1', called_directly=False, retries=0)
                try:
                    with (
                        override_settings(VERSION='v5.2.0'),
                        patch.object(task_obj, 'retry', side_effect=Retry('requeue')) as mock_retry,
                    ):
                        with self.assertRaises(Retry):
                            task_obj.run()
                finally:
                    task_obj.pop_request()

                mock_retry.assert_called_once_with(
                    countdown=STALE_WORKER_RETRY_COUNTDOWN,
                    max_retries=STALE_WORKER_MAX_RETRIES,
                )
                self.assertIsNone(cache.get(v_new_key))
                self.assertTrue(PeriodicTask.objects.filter(name=stale_name).exists())

                # Distributed lock was released even when retry raised.
                lock = DistributedLock(lock_name, expire=5)
                self.assertTrue(lock.acquire(blocking=False))
                lock.release()

                # Once retries are exhausted, skip cleanly without failing the task.
                task_obj.push_request(
                    id='req-stale-max',
                    called_directly=False,
                    retries=STALE_WORKER_MAX_RETRIES,
                )
                try:
                    with (
                        override_settings(VERSION='v5.2.0'),
                        patch.object(task_obj, 'retry') as mock_retry,
                    ):
                        task_obj.run()
                finally:
                    task_obj.pop_request()
                mock_retry.assert_not_called()
                self.assertTrue(PeriodicTask.objects.filter(name=stale_name).exists())

    def test_version_comparison_handles_semver_prerelease_and_non_semver(self) -> None:
        self.assertTrue(is_older_worker_version('v5.2.0', 'v5.2.1'))
        self.assertTrue(is_older_worker_version('v5.2.2', 'v5.2.10'))
        self.assertTrue(is_older_worker_version('v5.2.0-beta.1', 'v5.2.0'))
        self.assertTrue(is_older_worker_version('v5.2.0-beta.2', 'v5.2.0-beta.10'))
        self.assertTrue(is_older_worker_version('v5.2.0-rc2', 'v5.2.0-rc10'))
        self.assertTrue(is_older_worker_version('v5.2.0+build.1', 'v5.2.1+build.2'))
        self.assertTrue(is_older_worker_version('v5.2.0-rc1+build.9', 'v5.2.0-lts+build.1'))
        self.assertFalse(is_older_worker_version('v5.2.0-lts', 'v5.2.0'))
        self.assertFalse(is_older_worker_version('v5.2.0-beta.10', 'v5.2.0-beta.2'))
        self.assertFalse(is_older_worker_version('v5.2.1', 'v5.2.0'))
        self.assertFalse(is_older_worker_version('v5.2.0', 'v5.2.0'))
        self.assertFalse(is_older_worker_version('dev', 'v5.2.1'))

    def test_record_worker_version_lock_timeout_does_not_succeed_without_heartbeat(self) -> None:
        cache.delete(LATEST_WORKER_VERSION_CACHE_KEY)
        holder = DistributedLock(WORKER_VERSION_LOCK_NAME, expire=30)
        self.assertTrue(holder.acquire(blocking=False))
        try:
            with patch('ops.celery.utils.WORKER_VERSION_LOCK_TIMEOUT', 1):
                self.assertFalse(record_worker_version('v5.2.1', worker_id='timeout-new-worker'))
            self.assertNotIn('timeout-new-worker', get_worker_version_heartbeats())
        finally:
            holder.release()

        self.assertTrue(record_worker_version('v5.2.0', worker_id='old-after-timeout'))
        self.assertFalse(is_older_worker_version('v5.2.0', get_latest_worker_version()))

    def test_heartbeat_refresh_retries_immediately_when_version_is_not_recorded(self) -> None:
        monotonic = 5.0
        with (
            patch.object(heatbeat, '_last_worker_version_heartbeat_at', None),
            patch.object(heatbeat.time, 'monotonic', side_effect=lambda: monotonic),
            patch('ops.celery.heatbeat.record_worker_version', side_effect=[False, True]) as mock_record,
            patch('ops.celery.heatbeat.is_stale_worker_version', return_value=False),
        ):
            heatbeat._refresh_worker_version_heartbeat()
            self.assertEqual(mock_record.call_count, 1)
            self.assertIsNone(heatbeat._last_worker_version_heartbeat_at)

            monotonic += 10.0
            heatbeat._refresh_worker_version_heartbeat()
            self.assertEqual(mock_record.call_count, 2)
            self.assertEqual(heatbeat._last_worker_version_heartbeat_at, 15.0)

    def test_default_queue_heartbeat_retries_startup_dispatch_after_record_failure(self) -> None:
        version = 'v5.2.5-startup-retry'
        cache_key = get_app_ready_cache_key(version)
        cache.delete(cache_key)
        self.addCleanup(cache.delete, cache_key)
        sender = SimpleNamespace(
            hostname='celery@localhost',
            task_consumer=SimpleNamespace(queues=[SimpleNamespace(name='celery')]),
        )
        ready_file = Path('/tmp/worker_ready_celery')
        self.addCleanup(ready_file.unlink, missing_ok=True)

        with (
            override_settings(VERSION=version),
            patch('ops.celery.signal_handler.get_after_app_ready_tasks', return_value=['ops.tests.boot']),
            patch('ops.celery.signal_handler.subtask') as mock_subtask,
            patch('ops.celery.heatbeat.record_worker_version', side_effect=[False, True]),
            patch('ops.celery.heatbeat.is_stale_worker_version', return_value=False),
            patch.object(heatbeat.time, 'monotonic', return_value=5.0),
            patch('terminal.startup.CeleryTerminal'),
        ):
            heatbeat.worker_ready(sender=sender)
            mock_subtask.assert_not_called()
            self.assertFalse(startup_tasks_dispatched())

            heatbeat._refresh_worker_version_heartbeat(force=True)
            mock_subtask.assert_called_once_with('ops.tests.boot')
            self.assertTrue(startup_tasks_dispatched())

    def test_heartbeat_refresh_guards_stale_check_and_startup_dispatch_errors(self) -> None:
        sender = SimpleNamespace(
            hostname='celery@localhost',
            task_consumer=SimpleNamespace(queues=[SimpleNamespace(name='celery')]),
        )
        ready_file = Path('/tmp/worker_ready_celery')
        self.addCleanup(ready_file.unlink, missing_ok=True)

        with (
            patch.object(heatbeat, '_last_worker_version_heartbeat_at', None),
            patch.object(heatbeat.time, 'monotonic', return_value=5.0),
            patch('ops.celery.heatbeat.record_worker_version', return_value=False),
            patch('ops.celery.heatbeat.is_stale_worker_version', side_effect=RuntimeError('redis down')),
        ):
            heatbeat._refresh_worker_version_heartbeat(force=True)
            self.assertIsNone(heatbeat._last_worker_version_heartbeat_at)

        with (
            patch.object(heatbeat, '_last_worker_version_heartbeat_at', None),
            patch.object(heatbeat.time, 'monotonic', return_value=5.0),
            patch('ops.celery.heatbeat.record_worker_version', return_value=False),
            patch('ops.celery.heatbeat.is_stale_worker_version', return_value=True),
            patch('ops.celery.heatbeat._maybe_dispatch_startup_tasks') as mock_dispatch,
        ):
            heatbeat._refresh_worker_version_heartbeat(force=True)
            self.assertEqual(heatbeat._last_worker_version_heartbeat_at, 5.0)
            mock_dispatch.assert_not_called()

        with (
            patch.object(heatbeat, '_last_worker_version_heartbeat_at', None),
            patch.object(heatbeat.time, 'monotonic', return_value=5.0),
            patch('ops.celery.heatbeat.record_worker_version', return_value=True),
            patch('ops.celery.signal_handler.startup_tasks_dispatched', return_value=False),
            patch('ops.celery.signal_handler.on_app_ready', side_effect=RuntimeError('broker down')),
            patch('terminal.startup.CeleryTerminal') as mock_terminal,
        ):
            heatbeat.worker_ready(sender=sender)
            mock_terminal.return_value.start_runtime_heartbeat.assert_called_once()

    def test_clean_celery_periodic_tasks_aborts_when_newer_version_appears_mid_run(self) -> None:
        interval = IntervalSchedule.objects.create(every=60, period=IntervalSchedule.SECONDS)
        task_name = 'ops.tests.new_only_midrun'
        PeriodicTask.objects.create(name=task_name, task=task_name, interval=interval)

        class OldTasks(dict):
            recorded_new_version = False

            def __contains__(self, item: object) -> bool:
                if item == task_name and not self.recorded_new_version:
                    record_worker_version('v5.2.1', worker_id='new-midrun-worker')
                    self.recorded_new_version = True
                return dict.__contains__(self, item)

        old_tasks = OldTasks(
            (name, task) for name, task in celery_app.tasks.items() if name != task_name
        )
        with (
            override_settings(VERSION='v5.2.0'),
            patch.object(celery_app, 'tasks', old_tasks),
        ):
            clean_celery_periodic_tasks()
        self.assertTrue(PeriodicTask.objects.filter(name=task_name).exists())

        with override_settings(VERSION='v5.2.1'):
            clean_celery_periodic_tasks()
        self.assertFalse(PeriodicTask.objects.filter(name=task_name).exists())

    def test_startup_periodic_tasks_requeue_when_lock_is_busy(self) -> None:
        for task_obj, lock_name in (
            (clean_celery_periodic_tasks, CLEAN_CELERY_PERIODIC_TASKS_LOCK_NAME),
            (
                create_or_update_registered_periodic_tasks,
                CREATE_OR_UPDATE_REGISTERED_PERIODIC_TASKS_LOCK_NAME,
            ),
        ):
            with self.subTest(task=task_obj.name):
                holder = DistributedLock(lock_name, expire=10)
                self.assertTrue(holder.acquire(blocking=False))
                task_obj.push_request(id='req-lock-busy', called_directly=False, retries=0)
                try:
                    with patch.object(task_obj, 'retry', side_effect=Retry('requeue')) as mock_retry:
                        with self.assertRaises(Retry):
                            task_obj.run()
                    mock_retry.assert_called_once_with(
                        countdown=STALE_WORKER_RETRY_COUNTDOWN,
                        max_retries=STALE_WORKER_MAX_RETRIES,
                    )
                finally:
                    task_obj.pop_request()
                    holder.release()

    def test_lock_periodic_tasks_row_uses_update_conflicts_for_mysql_and_postgres(self) -> None:
        PeriodicTasks.objects.all().delete()
        with (
            patch('ops.celery.utils.connection') as mock_conn,
            patch.object(PeriodicTasks.objects, 'bulk_create') as mock_bulk_create,
        ):
            mock_conn.features.has_select_for_update = True
            mock_conn.features.supports_update_conflicts = True
            mock_conn.features.supports_update_conflicts_with_target = False
            _lock_periodic_tasks_row()
            self.assertEqual(mock_bulk_create.call_count, 1)
            self.assertEqual(
                mock_bulk_create.call_args.kwargs,
                {'update_conflicts': True, 'update_fields': ['last_update'], 'unique_fields': None},
            )

            mock_bulk_create.reset_mock()
            mock_conn.features.supports_update_conflicts_with_target = True
            _lock_periodic_tasks_row()
            self.assertEqual(mock_bulk_create.call_count, 1)
            self.assertEqual(
                mock_bulk_create.call_args.kwargs,
                {'update_conflicts': True, 'update_fields': ['last_update'], 'unique_fields': ['ident']},
            )


class PeriodicTaskConcurrencyTests(TransactionTestCase):
    def setUp(self) -> None:
        _cleanup_ops_caches()
        self.addCleanup(_cleanup_ops_caches)

    def _run_concurrently(self, fn: Callable[[], None], workers: int = 6) -> None:
        barrier = threading.Barrier(workers)

        def worker() -> None:
            try:
                barrier.wait(timeout=10)
                fn()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(worker) for _ in range(workers)]
            for future in futures:
                future.result(timeout=30)

    def test_create_or_update_celery_periodic_tasks_raises_when_lock_times_out(self) -> None:
        fake_lock = Mock()
        fake_lock.acquire.return_value = False
        with patch('ops.celery.utils.DistributedLock', return_value=fake_lock) as lock_cls:
            with self.assertRaises(AcquireFailed):
                create_or_update_celery_periodic_tasks({
                    'ops.tests.locked': {'task': 'ops.tests.locked', 'interval': 30},
                })
        lock_cls.assert_called_once_with(
            PERIODIC_TASK_SYNC_LOCK_NAME,
            expire=PERIODIC_TASK_SYNC_LOCK_EXPIRE,
        )
        fake_lock.acquire.assert_called_once_with(
            blocking=True,
            timeout=PERIODIC_TASK_SYNC_LOCK_TIMEOUT,
        )
        fake_lock.release.assert_not_called()

    def test_concurrent_sync_registered_tasks_creates_no_duplicates_or_errors(self) -> None:
        CeleryTask.objects.all().delete()
        expected_names = {f'ops.tests.concurrent_task_{i}' for i in range(15)}
        fake_tasks = {name: object() for name in expected_names}

        with patch.object(celery_app, 'tasks', fake_tasks):
            self._run_concurrently(sync_registered_tasks)

        self.assertEqual(CeleryTask.objects.count(), len(expected_names))
        self.assertEqual(set(CeleryTask.objects.values_list('name', flat=True)), expected_names)

    def test_sync_registered_tasks_waits_for_lock_instead_of_dropping_new_signature(self) -> None:
        CeleryTask.objects.all().delete()
        holder = DistributedLock(SYNC_REGISTERED_TASKS_LOCK_NAME, expire=10)
        self.assertTrue(holder.acquire(blocking=False))
        release_timer = threading.Timer(0.3, holder.release)
        release_timer.start()
        try:
            tasks_v2 = {'ops.tests.waited_task': object()}
            with patch.object(celery_app, 'tasks', tasks_v2):
                sync_registered_tasks()
        finally:
            release_timer.join(timeout=5)
            if holder.locked_by_me():
                holder.release()

        self.assertTrue(CeleryTask.objects.filter(name='ops.tests.waited_task').exists())

    def test_concurrent_create_or_update_periodic_tasks_creates_single_schedules_and_tasks(self) -> None:
        interval_every = 777
        crontab_filter = {
            'minute': '13',
            'hour': '4',
            'day_of_month': '5',
            'month_of_year': '6',
            'day_of_week': '1',
        }
        interval_name = 'ops.tests.concurrent_interval_task'
        crontab_name = 'ops.tests.concurrent_crontab_task'
        IntervalSchedule.objects.filter(every=interval_every, period=IntervalSchedule.SECONDS).delete()
        CrontabSchedule.objects.filter(**crontab_filter).delete()
        PeriodicTask.objects.filter(name__in=[interval_name, crontab_name]).delete()

        def register() -> None:
            create_or_update_celery_periodic_tasks({
                interval_name: {'task': interval_name, 'interval': interval_every, 'enabled': True},
            })
            create_or_update_celery_periodic_tasks({
                crontab_name: {'task': crontab_name, 'crontab': '13 4 5 6 1', 'enabled': True},
            })

        self._run_concurrently(register)

        self.assertEqual(
            IntervalSchedule.objects.filter(every=interval_every, period=IntervalSchedule.SECONDS).count(),
            1,
        )
        self.assertEqual(CrontabSchedule.objects.filter(**crontab_filter).count(), 1)
        self.assertEqual(PeriodicTask.objects.filter(name=interval_name).count(), 1)
        self.assertEqual(PeriodicTask.objects.filter(name=crontab_name).count(), 1)

    def test_concurrent_create_or_update_inside_atomic_requests_creates_no_duplicates_or_deadlocks(self) -> None:
        interval_every = 888
        crontab_filter = {
            'minute': '17',
            'hour': '5',
            'day_of_month': '6',
            'month_of_year': '7',
            'day_of_week': '2',
        }
        interval_name = 'ops.tests.atomic_interval_task'
        crontab_name = 'ops.tests.atomic_crontab_task'
        IntervalSchedule.objects.filter(every=interval_every, period=IntervalSchedule.SECONDS).delete()
        CrontabSchedule.objects.filter(**crontab_filter).delete()
        PeriodicTask.objects.filter(name__in=[interval_name, crontab_name]).delete()
        PeriodicTasks.objects.all().delete()

        def atomic_request() -> None:
            with transaction.atomic():
                create_or_update_celery_periodic_tasks({
                    interval_name: {'task': interval_name, 'interval': interval_every, 'enabled': True},
                })
                create_or_update_celery_periodic_tasks({
                    crontab_name: {'task': crontab_name, 'crontab': '17 5 6 7 2', 'enabled': True},
                })

        self._run_concurrently(atomic_request)

        self.assertEqual(
            IntervalSchedule.objects.filter(every=interval_every, period=IntervalSchedule.SECONDS).count(),
            1,
        )
        self.assertEqual(CrontabSchedule.objects.filter(**crontab_filter).count(), 1)
        self.assertEqual(PeriodicTask.objects.filter(name=interval_name).count(), 1)
        self.assertEqual(PeriodicTask.objects.filter(name=crontab_name).count(), 1)

    def test_concurrent_record_worker_version_never_downgrades_newer_version(self) -> None:
        versions = ['v5.2.0', 'v5.2.1', 'v5.2.0', 'v5.2.1', 'v5.2.0', 'v5.2.1']
        barrier = threading.Barrier(len(versions))

        def record(idx: int, ver: str) -> None:
            barrier.wait(timeout=10)
            record_worker_version(ver, worker_id=f'worker-{idx}')

        with ThreadPoolExecutor(max_workers=len(versions)) as executor:
            futures = [executor.submit(record, idx, ver) for idx, ver in enumerate(versions)]
            for future in futures:
                future.result(timeout=15)

        self.assertEqual(get_latest_worker_version(), 'v5.2.1')
