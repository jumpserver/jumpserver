import os
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

from celery import Celery
from celery.concurrency.thread import TaskPool

from common.management.commands.services import command
from common.management.commands.services.services.celery_base import CeleryBaseService
from ops.celery import app as celery_app, register_monitor_control
from ops.celery.const import QUEUE_THREAD_POOL
from ops.celery.monitor_control import pool_name
from ops.celery.queue_pool import QueueThreadPool
from ops.celery.utils import get_celery_status


class QueueServiceTests(TestCase):
    def test_vault_tasks_are_imported_independently_of_django_url_checks(self) -> None:
        self.assertIn('accounts.tasks.vault', celery_app.loader.default_modules)

    def test_isolated_worker_uses_one_supervised_service_and_process_local_pool(self) -> None:
        for size, combine in [('large', '0'), ('small', '0'), ('large', '1')]:
            with (
                self.subTest(size=size, combine=combine),
                patch.object(command, 'SERVER_SIZE', size),
                patch.dict(os.environ, {
                    'CELERY_ISOLATE_QUEUES_IN_PROCESS': '1', 'CELERY_COMBINE_QUEUES': combine,
                    'SERVER_HOSTNAME': 'node-a',
                }),
                patch('common.management.commands.services.services.celery_base.CELERY_WORKER_COUNT', 3),
            ):
                os.environ.pop('CELERY_CUSTOM_WORKER_POOL', None)
                workers = command.Services.get_service_objects(['celery'])
                self.assertEqual([w.name for w in workers], ['celery_combine'])
                args = workers[0].cmd
                self.assertEqual(args[:5], [
                    'env', f'CELERY_CUSTOM_WORKER_POOL={QUEUE_THREAD_POOL}', sys.executable, '-m', 'celery_worker',
                ])
                for flag, expected in [('-Q', 'ansible,celery'), ('-P', 'custom'), ('-c', '6'), ('-n', 'ansible,celery@node-a')]:
                    self.assertEqual(args[args.index(flag) + 1], expected)
                self.assertNotIn('CELERY_CUSTOM_WORKER_POOL', os.environ)
                self.assertEqual(command.Services.task_services(), [command.Services.celery_combine, command.Services.beat])

    def test_queue_isolation_is_enabled_by_default(self) -> None:
        for size, combine in [('large', '0'), ('small', '0'), ('large', '1')]:
            with (
                self.subTest(size=size, combine=combine),
                patch.object(command, 'SERVER_SIZE', size),
                patch.dict(os.environ, {'CELERY_COMBINE_QUEUES': combine}),
                patch('common.management.commands.services.services.celery_base.CELERY_WORKER_COUNT', 10),
            ):
                os.environ.pop('CELERY_ISOLATE_QUEUES_IN_PROCESS', None)
                workers = command.Services.get_service_objects(['celery'])
                self.assertEqual([w.name for w in workers], ['celery_combine'])
                args = workers[0].cmd
                self.assertEqual(args[args.index('-P') + 1], 'custom')
                self.assertEqual(args[args.index('-c') + 1], '20')

    def test_existing_service_layouts_use_the_thread_pool(self) -> None:
        for size, combine, queues in [
            ('large', '0', {'ansible', 'celery'}),
            ('small', '0', {'ansible,celery'}),
            ('large', '1', {'ansible,celery'}),
        ]:
            with (
                self.subTest(size=size, combine=combine),
                patch.object(command, 'SERVER_SIZE', size),
                patch.dict(os.environ, {'CELERY_ISOLATE_QUEUES_IN_PROCESS': '0', 'CELERY_COMBINE_QUEUES': combine}),
            ):
                workers = command.Services.get_service_objects(['celery'])
                self.assertEqual({w.queue for w in workers if isinstance(w, CeleryBaseService)}, queues)
                for worker in workers:
                    args = worker.cmd
                    self.assertEqual(args[:3], [sys.executable, '-m', 'celery_worker'])
                    self.assertEqual(args[args.index('-P') + 1], 'threads')
                    self.assertEqual(args[args.index('-c') + 1], str(worker.num))
                    self.assertEqual(args[args.index('-Q') + 1], worker.queue)

    def test_invalid_thread_count_is_reported_before_launch(self) -> None:
        with patch.dict(os.environ, {'CELERY_ISOLATE_QUEUES_IN_PROCESS': '1'}):
            for count in (-1, 'invalid'):
                with self.subTest(count=count), patch(
                    'common.management.commands.services.services.celery_base.CELERY_WORKER_COUNT', count,
                ):
                    worker = command.Services.get_service_objects(['celery'])[0]
                    with self.assertRaisesRegex(ValueError, 'CELERY_WORKER_COUNT'):
                        _ = worker.cmd

    def test_only_the_custom_pool_installs_the_second_queue_consumer(self) -> None:
        for pool in (TaskPool, QueueThreadPool):
            app = Celery(set_as_current=False)
            self.addCleanup(app.close)
            worker = Mock(app=app, pool_cls=pool)
            register_monitor_control(worker)
            steps = app.steps['consumer']
            self.assertEqual('ops.celery.queue_consumer:QueueConsumerStep' in steps, pool is QueueThreadPool)

    def test_monitor_treats_queue_pool_as_cooperative_threads(self) -> None:
        pool = QueueThreadPool(limit=2)
        self.addCleanup(pool.on_stop)
        self.assertEqual(pool_name(pool), 'threads')

    def test_health_checks_actual_subscriptions_with_one_inspect_call(self) -> None:
        for subscriptions, healthy in [
            ({'ansible,celery@node': ['ansible', 'celery']}, True),
            ({'first@node-a': ['celery'], 'second@node-b': ['ansible']}, True),
            ({'ansible,celery@node': ['celery']}, False),
            ({'celery@node-a': []}, False),
            ({}, False),
        ]:
            with self.subTest(subscriptions=subscriptions), patch('ops.celery.app.control.inspect') as inspect:
                inspect.return_value.active_queues.return_value = {
                    worker: [{'name': name} for name in queues] for worker, queues in subscriptions.items()
                }
                self.assertEqual(get_celery_status(), healthy)
                inspect.return_value.active_queues.assert_called_once_with()
                inspect.return_value.ping.assert_not_called()
