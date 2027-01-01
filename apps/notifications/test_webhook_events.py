from unittest.mock import patch

from django.test import TestCase, override_settings

from notifications.models import Webhook, WebhookDelivery
from notifications.webhooks import catalog
from notifications.webhooks.emit import emit_event, ui_url, user_party
from notifications.webhooks.events import get_event_types
from orgs.models import Organization
from orgs.utils import set_current_org
from users.models import User


@override_settings(XPACK_LICENSE_IS_VALID=True)
class WebhookEventTestCase(TestCase):
    def setUp(self):
        Organization.expire_orgs_mapping()
        self.org = Organization.default()
        set_current_org(self.org)
        self.events: list[str] = []

    def subscribe(self, *codes: str, **kwargs) -> Webhook:
        kwargs.setdefault('name', f'Hook {Webhook.objects.count()}')
        return Webhook.objects.create(url='https://8.8.8.8/hook', events=list(codes), **kwargs)

    def deliveries(self, code: str | None = None):
        queryset = WebhookDelivery.objects.all()
        if code:
            queryset = queryset.filter(event_type=code)
        return list(queryset)


class EmitEventTests(WebhookEventTestCase):
    def test_catalog_events_are_registered_with_samples(self):
        codes = {event.code for event in get_event_types()}
        self.assertIn('session.started', codes)
        self.assertIn('webhook.ping', codes)
        for event in get_event_types():
            for key in event.detail_fields:
                self.assertIn(key, dict(event.summary_fields) | event.sample_data, event.code)

    def test_emit_queues_for_subscribed_webhooks_only(self):
        first = self.subscribe(catalog.SESSION_STARTED.code)
        second = self.subscribe(catalog.SESSION_STARTED.code)
        self.subscribe(catalog.SESSION_FINISHED.code)
        self.subscribe(catalog.SESSION_STARTED.code, is_active=False)

        user = User.objects.create(username='emit-user', name='Emit', email='emit@example.com')
        with self.captureOnCommitCallbacks(execute=False):
            count = emit_event(
                catalog.SESSION_STARTED, org_id=self.org.id, actor=user_party(user),
                data={'asset': 'web-01', 'count': 1},
            )
        self.assertEqual(count, 2)
        self.assertEqual({d.webhook_id for d in self.deliveries()}, {first.id, second.id})
        payload = self.deliveries()[0].payload
        self.assertEqual(payload['org'], {'id': str(self.org.id), 'name': self.org.name})
        self.assertEqual(payload['actor']['username'], 'emit-user')

    def test_system_events_have_no_organization(self):
        webhook = self.subscribe(catalog.STORAGE_CONNECTIVITY_FAILED.code)
        with self.captureOnCommitCallbacks(execute=False):
            emit_event(catalog.STORAGE_CONNECTIVITY_FAILED, org_id=Organization.ROOT_ID)
        delivery = WebhookDelivery.objects.get()
        self.assertEqual(delivery.webhook_id, webhook.id)
        self.assertIsNone(delivery.payload['org'])

    def test_dedupe_key_queues_one_delivery(self):
        self.subscribe(catalog.SESSION_FINISHED.code)
        with self.captureOnCommitCallbacks(execute=False):
            emit_event(catalog.SESSION_FINISHED, dedupe_key='s1')
            emit_event(catalog.SESSION_FINISHED, dedupe_key='s1')
            emit_event(catalog.SESSION_FINISHED, dedupe_key='s2')
        self.assertEqual(len(self.deliveries()), 2)

    def test_license_and_failures_never_break_the_caller(self):
        self.subscribe(catalog.SESSION_STARTED.code)
        with override_settings(XPACK_LICENSE_IS_VALID=False):
            self.assertEqual(emit_event(catalog.SESSION_STARTED), 0)
        with patch('notifications.webhooks.delivery.matching_webhooks', side_effect=RuntimeError):
            self.assertEqual(emit_event(catalog.SESSION_STARTED), 0)
        self.assertEqual(self.deliveries(), [])

    @override_settings(SITE_URL='https://jms.example.com/')
    def test_ui_url(self):
        self.assertEqual(
            ui_url('/audit/audits/sessions/s1', 'o1'),
            'https://jms.example.com/ui/#/audit/audits/sessions/s1?oid=o1',
        )
        with override_settings(SITE_URL=''):
            self.assertEqual(ui_url('/x'), '')


class TriggerTests(WebhookEventTestCase):
    def setUp(self):
        super().setUp()
        from notifications.webhooks.events import get_event_types
        self.subscribe(*[event.code for event in get_event_types()])

    def codes(self) -> list[str]:
        return sorted(d.event_type for d in self.deliveries())

    def emitted(self, func, *args, **kwargs):
        with self.captureOnCommitCallbacks(execute=False):
            func(*args, **kwargs)

    def make_session(self, **kwargs):
        from terminal.models import Session
        values = {
            'user': 'Alice(alice)', 'user_id': '', 'asset': 'web-01', 'account': 'root(root)',
            'account_id': '', 'protocol': 'ssh', 'remote_addr': '203.0.113.10', 'org_id': self.org.id,
        }
        values.update(kwargs)
        return Session.objects.create(**values)

    def test_one_license_check_for_multiple_subscribers(self) -> None:
        from notifications.webhooks import triggers

        self.subscribe(catalog.SESSION_STARTED.code)
        session = self.make_session()
        with (
            patch('notifications.webhooks.is_enabled', return_value=True) as enabled,
            patch('notifications.tasks.deliver_webhook.apply_async') as dispatch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            triggers.session_started(session)
        enabled.assert_called_once_with()
        self.assertEqual(dispatch.call_count, 2)
        self.assertEqual(self.codes(), ['session.started', 'session.started'])

    def test_session_lifecycle(self):
        from terminal.api.session.task import create_sessions_tasks
        from terminal.serializers import SessionSerializer
        from django.utils import timezone

        session = self.make_session()
        admin = User.objects.create(username='kill-admin', name='Kill', email='kill@example.com')
        with self.captureOnCommitCallbacks(execute=False):
            catalog_session = session
            from notifications.webhooks import triggers
            triggers.session_started(catalog_session)
            create_sessions_tasks([session.id], admin)
            serializer = SessionSerializer()
            serializer.update(session, {'is_finished': True, 'date_end': timezone.now()})
            # A later update of a finished session is not a second finish.
            serializer.update(session, {'has_replay': True})
        self.assertEqual(self.codes(), ['session.finished', 'session.started', 'session.terminated'])
        finished = WebhookDelivery.objects.get(event_type='session.finished').payload
        self.assertEqual(finished['org']['id'], str(self.org.id))
        self.assertEqual(finished['data']['asset'], 'web-01')
        self.assertIsNotNone(finished['data']['duration'])
        terminated = WebhookDelivery.objects.get(event_type='session.terminated').payload
        self.assertEqual(terminated['actor']['username'], 'kill-admin')

    def test_insecure_commands_by_risk_level(self):
        from notifications.webhooks import triggers
        from terminal.const import RiskLevelChoices

        session = self.make_session()
        with self.captureOnCommitCallbacks(execute=False):
            for level in (
                    RiskLevelChoices.reject, RiskLevelChoices.review_reject,
                    RiskLevelChoices.warning, RiskLevelChoices.accept,
            ):
                triggers.insecure_command({
                    'input': 'rm -rf /data', 'asset': 'web-01', 'user': 'alice', 'session': str(session.id),
                    'risk_level': level, 'timestamp': 1700000000, 'org_id': '',
                }, session)
            # Components may resend the same alert.
            triggers.insecure_command({
                'input': 'rm -rf /data', 'asset': 'web-01', 'user': 'alice', 'session': str(session.id),
                'risk_level': RiskLevelChoices.reject, 'timestamp': 1700000000,
            }, session)
        self.assertEqual(self.codes(), ['command.rejected', 'command.review_rejected', 'command.warning'])
        payload = WebhookDelivery.objects.get(event_type='command.rejected').payload
        # Command text is a detail and stays out unless the webhook includes details.
        self.assertNotIn('command', payload['data'])
        self.assertEqual(payload['org']['id'], str(self.org.id))

    def test_failed_file_transfer(self):
        from audits.models import FTPLog

        with self.captureOnCommitCallbacks(execute=False):
            FTPLog.objects.create(user='alice', asset='web-01', account='root', operate='download',
                                  filename='/etc/hosts', is_success=True, remote_addr='203.0.113.10')
            log = FTPLog.objects.create(user='alice', asset='web-01', account='root', operate='download',
                                        filename='/etc/passwd', is_success=False, remote_addr='203.0.113.10')
            log.save()
        self.assertEqual(self.codes(), ['file.transfer.failed'])

    def test_asset_permission_created_and_deleted(self):
        from perms.models import AssetPermission

        with self.captureOnCommitCallbacks(execute=False):
            perm = AssetPermission.objects.create(name='Webhook perm')
            perm.name = 'Renamed'
            perm.save()
            perm.delete()
        self.assertEqual(self.codes(), ['permission.created', 'permission.deleted'])

    def test_password_change_is_not_reported_for_new_users(self):
        with self.captureOnCommitCallbacks(execute=False):
            user = User(username='pw-user', name='Password', email='pw@example.com')
            user.password_raw = 'Initial-Password-1'
            user.save()
            self.assertEqual(self.codes(), [])
            user.password_raw = 'Changed-Password-2'
            user.save()
        self.assertEqual(self.codes(), ['user.password.changed'])
        payload = self.deliveries()[0].payload
        self.assertIsNone(payload['org'])
        self.assertEqual(payload['resource']['name'], 'pw-user')

    def test_failed_job_execution(self):
        from ops.const import JobStatus
        from ops.models import JobTemplate, JobExecution

        job = JobTemplate.objects.create(name='webhook-job', instant=False, args='echo 1', module='shell')
        execution = JobExecution.objects.create(job_template=job, status=JobStatus.running)
        with self.captureOnCommitCallbacks(execute=False):
            execution.status = JobStatus.success
            execution.finish_task()
            self.assertEqual(self.codes(), [])
            execution.status = JobStatus.failed
            execution.finish_task()
            execution.finish_task()
        self.assertEqual(self.codes(), ['job.execution.failed'])

    @override_settings(SITE_URL='https://jms.example.com')
    def test_failed_job_execution_links_to_its_workspace(self):
        from ops.const import JobStatus
        from ops.models import JobTemplate, JobExecution
        from workspaces.models import Workspace
        from users.models import User

        user = User.objects.create(username='webhook-job-user', name='webhook-job-user', email='wj@example.com')
        workspace = Workspace.objects.get_or_create_personal(user)
        for job_workspace, segment in ((workspace, str(workspace.id)), (None, 'personal')):
            job = JobTemplate.objects.create(
                name=f'webhook-job-{segment}', instant=False, args='echo 1', module='shell', workspace=job_workspace,
            )
            execution = JobExecution.objects.create(job_template=job, status=JobStatus.failed)
            with self.captureOnCommitCallbacks(execute=False):
                execution.finish_task()
            payload = WebhookDelivery.objects.get(payload__resource__id=str(execution.id)).payload
            self.assertEqual(
                payload['detail_url'],
                f'https://jms.example.com/ui/#/jobs/executions/{execution.id}?workspace={segment}&oid={self.org.id}',
            )

    def test_login_block_is_reported_once_per_lock_window(self):
        from authentication.notifications import publish_login_blocked

        with patch('authentication.notifications.LoginBlockedMessage'), \
                self.captureOnCommitCallbacks(execute=False):
            publish_login_blocked('user', 'alice', '203.0.113.10', 5, 30)
            publish_login_blocked('user', 'alice', '203.0.113.10', 5, 30)
        self.assertEqual(self.codes(), ['user.login.blocked'])

    def test_ticket_events(self):
        from types import SimpleNamespace
        from notifications.webhooks import triggers

        applicant = User.objects.create(username='applicant', name='Applicant', email='a@example.com')
        ticket = SimpleNamespace(
            id='t1', org_id=self.org.id, title='Access web-01', serial_num='1', type='apply_asset',
            applicant=applicant, get_type_display=lambda: 'Apply asset',
        )

        def event(pk, kind, state):
            return SimpleNamespace(id=pk, type=kind, actor=None, instance=SimpleNamespace(state=state))

        with self.captureOnCommitCallbacks(execute=False):
            triggers.ticket_event(ticket, event(1, 'workflow.started', 'pending'))
            triggers.ticket_event(ticket, event(2, 'approval.created', 'pending'))
            triggers.ticket_event(ticket, event(3, 'workflow.completed', 'approved'))
            triggers.ticket_event(ticket, event(4, 'workflow.completed', 'rejected'))
            triggers.ticket_event(ticket, event(5, 'workflow.cancelled', 'cancelled'))
        self.assertEqual(
            self.codes(), ['ticket.approved', 'ticket.closed', 'ticket.created', 'ticket.rejected'],
        )

    def test_component_alerts_are_reported_hourly(self):
        from types import SimpleNamespace
        from django.utils.translation import gettext_lazy
        from notifications.webhooks import triggers

        term = SimpleNamespace(id='term-1', name='koko-01', type='koko', __str__=lambda self: 'koko-01')
        message = gettext_lazy('Memory used more than {max_threshold}%: => {value}')
        with self.captureOnCommitCallbacks(execute=False):
            triggers.component_performance_alerts([(term, [(message, {'name': 'koko-01', 'value': 91, 'max_threshold': 85})])])
            triggers.component_performance_alerts([(term, [(message, {'name': 'koko-01', 'value': 93, 'max_threshold': 85})])])
        self.assertEqual(self.codes(), ['system.component.performance_alert'])
        self.assertIsNone(self.deliveries()[0].payload['org'])

    @override_settings(XPACK_LICENSE_IS_VALID=False)
    def test_unlicensed_secret_change_skips_execution_lookup(self) -> None:
        from accounts.models import AutomationExecution, ChangeSecretRecord
        from accounts.signal_handlers import on_change_secret_record_failed

        record = ChangeSecretRecord(execution_id=AutomationExecution().pk, status='failed')
        with self.assertNumQueries(0):
            on_change_secret_record_failed(ChangeSecretRecord, record)

    def test_failed_secret_change_but_not_push(self):
        from accounts.models import AutomationExecution, ChangeSecretRecord

        change = AutomationExecution.objects.create(type='change_secret')
        push = AutomationExecution.objects.create(type='push_account')
        with self.captureOnCommitCallbacks(execute=False):
            record = ChangeSecretRecord.objects.create(execution=change, status='pending')
            ChangeSecretRecord.objects.create(execution=push, status='failed', error='denied')
            record.status = 'failed'
            record.error = 'Authentication failed'
            record.save()
            record.save()
        self.assertEqual(self.codes(), ['account.secret_change.failed'])
        self.assertEqual(self.deliveries()[0].payload['data']['error'], 'Authentication failed')

    def test_trigger_errors_do_not_reach_the_caller(self):
        from notifications.webhooks import triggers

        triggers.session_started(None)
        triggers.job_execution_failed(object())
        self.assertEqual(self.codes(), [])
