from contextvars import copy_context
from unittest.mock import Mock, patch
from uuid import uuid4

from celery import Task
from celery.app.task import Context
from django.test import TestCase, override_settings
from django.utils import timezone, translation

from common.local import thread_local
from ops.models import CeleryTask, CeleryTaskExecution
from ops.signal_handlers import on_celery_task_post_run, on_celery_task_pre_run, task_sent_handler


class TaskExecutionSignalTests(TestCase):
    def setUp(self) -> None:
        self.task_id = str(uuid4())
        self.task_name = 'ops.tests.example'
        CeleryTask.objects.create(name=self.task_name)
        self.enterContext(patch('ops.signal_handlers.close_old_connections'))

    def publish(self) -> None:
        task_sent_handler(headers={'task': self.task_name, 'id': self.task_id}, body=([], {}, None))

    def test_common_task_starts_with_one_query_and_restores_context(self) -> None:
        self.publish()
        kwargs = {'__current_lang': 'en', '__current_org_id': 'org', 'value': 1}
        with patch('ops.signal_handlers.set_current_org') as org, patch('ops.signal_handlers.translation.activate') as lang:
            with self.assertNumQueries(1):
                on_celery_task_pre_run(self.task_id, kwargs)
        org.assert_called_once_with('org')
        lang.assert_called_once_with('en')
        self.assertEqual(kwargs, {'value': 1})
        self.assertEqual(CeleryTaskExecution.objects.get(pk=self.task_id).state, 'RUNNING')

    def test_delayed_publish_is_picked_up_after_first_short_wait(self) -> None:
        with patch('ops.signal_handlers.time.sleep', side_effect=lambda delay: self.publish()) as sleep:
            on_celery_task_pre_run(self.task_id, {})
        sleep.assert_called_once_with(0.1)
        self.assertEqual(CeleryTaskExecution.objects.get(pk=self.task_id).state, 'RUNNING')

    @override_settings(NOTIFICATION_WORKER_ISOLATED=False, LANGUAGE_CODE='en')
    def test_shared_thread_resets_context_only_for_worker_tasks(self) -> None:
        self.publish()

        def check_context(eager: bool) -> None:
            thread_local.set('current_org_id', 'previous')
            translation.activate('fr')
            task = Mock(spec=Task, request=Context(is_eager=eager))
            kwargs = {'__current_org_id': None, '__current_lang': None}
            on_celery_task_pre_run(self.task_id, kwargs, task=task)
            self.assertEqual(thread_local.get('current_org_id'), 'previous' if eager else None)
            self.assertEqual(translation.get_language(), 'fr' if eager else 'en')

        for eager in (False, True):
            with self.subTest(eager=eager):
                copy_context().run(check_context, eager)

    def test_retry_preserves_execution_and_previous_attempt_cannot_overwrite_it(self) -> None:
        self.publish()
        first = Mock(spec=Task, request=Context(retries=0))
        retry = Mock(spec=Task, request=Context(retries=1))
        on_celery_task_pre_run(self.task_id, {}, task=first)
        self.publish()
        on_celery_task_pre_run(self.task_id, {}, task=retry)
        on_celery_task_post_run(self.task_id, 'RETRY', task=first)
        execution = CeleryTaskExecution.objects.get(pk=self.task_id)
        self.assertEqual(execution.state, 'RUNNING')
        self.assertEqual(execution.date_start, retry.request.get('jms_execution_started_at'))
        on_celery_task_post_run(self.task_id, 'SUCCESS', task=retry)
        execution.refresh_from_db()
        self.assertEqual(execution.state, 'SUCCESS')
        self.assertTrue(execution.is_finished)

    def test_retry_reopens_legacy_finished_retry_row(self) -> None:
        self.publish()
        qs = CeleryTaskExecution.objects.filter(pk=self.task_id)
        qs.update(state='RETRY', date_finished=timezone.now(), is_finished=True)
        on_celery_task_pre_run(self.task_id, {})
        execution = qs.get()
        self.assertEqual(execution.state, 'RUNNING')
        self.assertFalse(execution.is_finished)
        self.assertIsNone(execution.date_finished)

    def test_retry_stays_unfinished_until_final_attempt(self) -> None:
        self.publish()
        on_celery_task_pre_run(self.task_id, {})
        on_celery_task_post_run(self.task_id, 'RETRY')
        execution = CeleryTaskExecution.objects.get(pk=self.task_id)
        self.assertEqual(execution.state, 'RETRY')
        self.assertFalse(execution.is_finished)
        self.assertIsNone(execution.date_finished)

    def test_completed_or_revoked_execution_cannot_be_reopened(self) -> None:
        self.publish()
        qs = CeleryTaskExecution.objects.filter(pk=self.task_id)
        with patch('ops.signal_handlers.time.sleep') as sleep:
            for state in ('REVOKED', 'SUCCESS', 'FAILURE'):
                with self.subTest(state=state):
                    qs.update(state=state, is_finished=True)
                    on_celery_task_pre_run(self.task_id, {})
                    on_celery_task_post_run(self.task_id, 'SUCCESS')
                    self.assertEqual(qs.get().state, state)
        sleep.assert_not_called()

    def test_no_creator_lookup_or_write_for_an_ordinary_task(self) -> None:
        self.publish()
        execution = CeleryTaskExecution.objects.get(pk=self.task_id)
        with self.assertNumQueries(0):
            execution.set_creator_if_need()

    def test_job_creator_is_added_without_saving_stale_execution_fields(self) -> None:
        self.publish()
        execution = CeleryTaskExecution.objects.get(pk=self.task_id)
        execution.name = 'ops.tasks.run_ops_job'
        execution.args = [str(uuid4())]
        creator_id = uuid4()
        with patch('ops.models.JobTemplate.objects.filter') as jobs:
            jobs.return_value.values_list.return_value.first.return_value = creator_id
            with self.assertNumQueries(1):
                execution.set_creator_if_need()
        execution.refresh_from_db()
        self.assertEqual(execution.creator_id, creator_id)
        self.assertEqual(execution.name, self.task_name)
