import os
import sys
from unittest import TestCase
from unittest.mock import patch

from django.conf import settings

from common.management.commands.services import command
from common.management.commands.services.services.celery_base import CeleryBaseService
from ops.celery import app as celery_app
from ops.celery.utils import get_celery_status


class QueueServiceTests(TestCase):
    def test_vault_tasks_are_imported_independently_of_django_url_checks(self) -> None:
        self.assertIn('accounts.tasks.vault', celery_app.loader.default_modules)

    def test_native_worker_layout_and_beat_owner(self) -> None:
        for size, combine, isolated, queues in [
            ('large', '0', True, {'ansible', 'celery', 'notifications'}),
            ('small', '0', True, {'ansible,celery', 'notifications'}),
            ('large', '1', True, {'ansible,celery', 'notifications'}),
            ('large', '0', False, {'ansible', 'celery,notifications'}),
            ('small', '0', False, {'ansible,celery,notifications'}),
            ('large', '1', False, {'ansible,celery,notifications'}),
        ]:
            for embed in (None, '1', '0'):
                with (
                    self.subTest(size=size, combine=combine, isolated=isolated, embed=embed),
                    patch.object(command, 'SERVER_SIZE', size),
                    patch.object(settings, 'NOTIFICATION_WORKER_ISOLATED', isolated),
                    patch.object(settings, 'NOTIFICATION_WORKER_COUNT', 3),
                    patch('common.management.commands.services.services.celery_base.CELERY_WORKER_COUNT', '7'),
                    patch.dict(os.environ, CELERY_COMBINE_QUEUES=combine),
                ):
                    if embed is None:
                        os.environ.pop('CELERY_EMBED_BEAT', None)
                    else:
                        os.environ['CELERY_EMBED_BEAT'] = embed
                    services = command.Services.get_service_objects(['task'])
                    workers = [s for s in services if isinstance(s, CeleryBaseService)]
                    self.assertEqual({w.queue for w in workers}, queues)
                    self.assertEqual('celery_notifications' in command.Services.export_services_values(), isolated)
                    self.assertEqual(sum('notifications' in w.queue.split(',') for w in workers), 1)
                    self.assertEqual(sum(s.name == 'beat' for s in services), int(embed == '0'))
                    for worker in workers:
                        args = worker.cmd
                        self.assertEqual(args[:3], [sys.executable, '-m', 'celery_worker'])
                        notifications = worker.queue == 'notifications'
                        self.assertEqual(args[args.index('-P') + 1], 'prefork' if notifications else 'threads')
                        self.assertEqual('--prefetch-multiplier=1' in args, notifications)
                        expected = 3 if notifications else 7
                        if not isolated and 'notifications' in worker.queue.split(','):
                            expected += 3
                        self.assertEqual(args[args.index('-c') + 1], str(expected))
                        self.assertEqual(args[args.index('-Q') + 1], worker.queue)
                        self.assertEqual(args[args.index('-n') + 1].split('@')[0], worker.queue)
                        self.assertEqual(
                            '--jms-embed-beat' in args,
                            embed != '0' and 'celery' in worker.queue.split(','),
                        )

    def test_invalid_thread_count_is_reported_before_launch(self) -> None:
        for count in (-1, 0, 'invalid'):
            with (
                self.subTest(count=count),
                patch.object(settings, 'NOTIFICATION_WORKER_ISOLATED', False),
                patch('common.management.commands.services.services.celery_base.CELERY_WORKER_COUNT', count),
            ):
                worker = command.Services.get_service_objects(['celery_default'])[0]
                with self.assertRaisesRegex(ValueError, 'CELERY_WORKER_COUNT'):
                    _ = worker.cmd

    def test_health_checks_actual_subscriptions_with_one_inspect_call(self) -> None:
        for subscriptions, healthy in [
            ({'ansible,celery@node': ['ansible', 'celery'], 'notifications@node': ['notifications']}, True),
            ({'ansible,celery,notifications@node': ['ansible', 'celery', 'notifications']}, True),
            ({'ansible@node': ['ansible'], 'celery,notifications@node': ['celery', 'notifications']}, True),
            ({'first@node-a': ['celery'], 'second@node-b': ['ansible'], 'third@node-c': ['notifications']}, True),
            ({'ansible,celery@node': ['ansible', 'celery']}, False),
            ({'ansible,celery@node': ['celery'], 'notifications@node': ['notifications']}, False),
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
