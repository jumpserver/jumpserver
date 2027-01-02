import os
import select
import sys
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from celery.app.routes import prepare
from django.test import TestCase as DjangoTestCase
from kombu.asynchronous import Hub

from common.management.commands.services import command
from common.management.commands.services.services.celery_base import CeleryBaseService
from common.utils.verify_code import VERIFY_CODE_TASKS, SendAndVerifyCodeUtil
from ops.celery import TASK_DEFAULT_PRIORITY, TASK_PRIORITIES, app as celery_app
from ops.celery.thread_pool import TaskPool
from ops.celery.utils import get_celery_status


class QueueServiceTests(TestCase):
    def test_vault_tasks_are_imported_independently_of_django_url_checks(self) -> None:
        self.assertIn('accounts.tasks.vault', celery_app.loader.default_modules)

    def test_native_worker_layout_and_beat_owner(self) -> None:
        for size, combine, queues in [
            ('large', '0', {'ansible', 'celery,notifications'}),
            ('small', '0', {'ansible,celery,notifications'}),
            ('large', '1', {'ansible,celery,notifications'}),
        ]:
            for embed in (None, '1', '0'):
                with (
                    self.subTest(size=size, combine=combine, embed=embed),
                    patch.object(command, 'SERVER_SIZE', size),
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
                    self.assertNotIn('celery_notifications', command.Services.export_services_values())
                    self.assertEqual(sum(s.name == 'beat' for s in services), int(embed == '0'))
                    for worker in workers:
                        args = worker.cmd
                        self.assertEqual(args[:3], [sys.executable, '-m', 'celery_worker'])
                        self.assertEqual(args[args.index('-P') + 1], 'threads')
                        # One native thread pool per worker, with no per-queue reservations.
                        self.assertEqual(args[args.index('-c') + 1], '7')
                        self.assertEqual(args[args.index('-Q') + 1], worker.queue)
                        self.assertEqual(args[args.index('-n') + 1].split('@')[0], worker.queue)
                        self.assertEqual(
                            '--jms-embed-beat' in args,
                            embed != '0' and 'celery' in worker.queue.split(','),
                        )

    def test_workers_fetch_only_when_a_thread_is_free(self) -> None:
        # Prefetched messages run in arrival order and would bypass priorities.
        self.assertTrue(celery_app.conf.worker_disable_prefetch)

    def test_invalid_thread_count_is_reported_before_launch(self) -> None:
        for count in (-1, 0, 'invalid'):
            with (
                self.subTest(count=count),
                patch('common.management.commands.services.services.celery_base.CELERY_WORKER_COUNT', count),
            ):
                worker = command.Services.get_service_objects(['celery_default'])[0]
                with self.assertRaisesRegex(ValueError, 'CELERY_WORKER_COUNT'):
                    _ = worker.cmd

    def test_health_checks_actual_subscriptions_with_one_inspect_call(self) -> None:
        for subscriptions, healthy in [
            ({'ansible,celery,notifications@node': ['ansible', 'celery', 'notifications']}, True),
            ({'ansible@node': ['ansible'], 'celery,notifications@node': ['celery', 'notifications']}, True),
            ({'first@node-a': ['celery'], 'second@node-b': ['ansible'], 'third@node-c': ['notifications']}, True),
            ({'ansible,celery@node': ['ansible', 'celery']}, False),
            ({'ansible@node': ['ansible'], 'celery@node': ['celery']}, False),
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


class TaskPriorityTests(DjangoTestCase):
    # Publishing records task executions, so roll them back after each test.
    def test_priorities_are_set_for_every_publish_path(self) -> None:
        self.assertTrue(VERIFY_CODE_TASKS <= TASK_PRIORITIES.keys())
        email = 'user@example.com'
        mail_args = ('subject', 'message', [email])
        sms_code = {'args': ('+8613800138000',), 'kwargs': {'code': '123456'}}
        mail_code = {'args': ('subject', email), 'kwargs': {'message': 'test'}}
        cases = [
            ('common.utils.verify_code.send_sms_async', sms_code, 0),
            ('common.utils.verify_code.send_verify_mail_async', mail_code, 0),
            ('authentication.tasks.authenticate_radius_push', {'args': ('key', 'attempt')}, 0),
            ('notifications.notifications.publish_task', {'args': ([], {})}, 3),
            ('common.tasks.send_mail_async', {'args': mail_args}, 3),
            ('ops.tasks.clean_celery_periodic_tasks', {}, TASK_DEFAULT_PRIORITY),
            ('common.tasks.send_mail_async', {'args': mail_args, 'priority': 9}, 9),
            ('ops.tasks.clean_celery_periodic_tasks', {'priority': 0}, 0),
        ]
        self.assertEqual(TASK_DEFAULT_PRIORITY, 6)
        with patch('kombu.messaging.Producer.publish') as publish:
            for name, options, expected in cases:
                for via_task in (True, False):
                    with self.subTest(name=name, options=options, via_task=via_task):
                        publish.reset_mock()
                        if via_task:
                            celery_app.tasks[name].apply_async(**options)
                        else:
                            celery_app.send_task(name, **options)
                        self.assertEqual(publish.call_args.kwargs['priority'], expected)

    def test_unregistered_task_uses_default_priority(self) -> None:
        # A name-only publisher has no local task definition for the audit callback.
        with (
            patch('kombu.messaging.Producer.publish') as publish,
            patch(
                'audits.signal_handlers.activity_log.ActivityLogHandler.task_log_for_celery',
                return_value=([], '', ''),
            ),
        ):
            celery_app.send_task('xpack.unregistered.task')
            self.assertEqual(publish.call_args.kwargs['priority'], TASK_DEFAULT_PRIORITY)

    def test_login_codes_are_published_at_the_highest_priority(self) -> None:
        # The real sending path, not a bare apply_async(), must not override it.
        with patch('kombu.messaging.Producer.publish') as publish, patch('common.utils.verify_code.cache'):
            for backend, target in (('sms', '+8613800138000'), ('email', 'user@example.com')):
                with self.subTest(backend=backend):
                    publish.reset_mock()
                    SendAndVerifyCodeUtil(target, code='123456', backend=backend).gen_and_send()
                    self.assertEqual(publish.call_args.kwargs['routing_key'], 'notifications')
                    self.assertEqual(publish.call_args.kwargs['priority'], 0)

    def test_long_deployment_tasks_leave_the_shared_queue(self) -> None:
        did = str(uuid4())
        cases = (
            ('terminal.tasks.run_applet_host_deployment', (did, True)),
            ('terminal.tasks.run_app_provider_deployment', (did,)),
            ('terminal.tasks.publish_virtual_app', (did,)),
            ('terminal.tasks.run_app_provider_deployments', ([did],)),
            ('terminal.tasks.run_applet_host_deployment_install_applet', ([did], did)),
            ('terminal.tasks.run_applet_host_deployment_uninstall_applet', ([did], did)),
        )
        with patch('kombu.messaging.Producer.publish') as publish:
            for name, args in cases:
                for via_task in (True, False):
                    with self.subTest(name=name, via_task=via_task):
                        publish.reset_mock()
                        if via_task:
                            celery_app.tasks[name].apply_async(args=args)
                        else:
                            celery_app.send_task(name, args=args)
                        self.assertEqual(publish.call_args.kwargs['routing_key'], 'ansible')
                        self.assertEqual(publish.call_args.kwargs['priority'], TASK_DEFAULT_PRIORITY)

    def test_explicit_deployment_route_takes_precedence(self) -> None:
        name = 'terminal.tasks.publish_virtual_app'
        routes = prepare([{name: {'queue': 'celery'}}, *celery_app.conf.task_routes])
        with (
            patch.object(celery_app.amqp.router, 'routes', routes),
            patch('kombu.messaging.Producer.publish') as publish,
        ):
            celery_app.tasks[name].apply_async(args=(str(uuid4()),))
            self.assertEqual(publish.call_args.kwargs['routing_key'], 'celery')


class WakingThreadPoolTests(TestCase):
    def test_finished_task_wakes_the_event_loop_after_releasing_its_slot(self) -> None:
        hub, pool = Hub(), TaskPool(limit=1)
        self.addCleanup(hub.close)
        pool.register_with_event_loop(hub)
        self.assertIn(pool._wake_reader, hub.readers)

        def readable() -> bool:
            return bool(select.select([pool._wake_reader], [], [], 0)[0])

        # The request callback releases the slot; the wakeup must follow it.
        woken_before_callback = []
        result = pool.on_apply(
            lambda: None, (), {}, callback=lambda _: woken_before_callback.append(readable()),
        )
        result.wait(5)
        self.assertTrue(select.select([pool._wake_reader], [], [], 5)[0])
        self.assertEqual(woken_before_callback, [False])

        pool._drain()
        self.assertFalse(readable())
        pool.on_stop()
