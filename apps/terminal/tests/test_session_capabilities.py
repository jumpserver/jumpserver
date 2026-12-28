from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIRequestFactory, APITestCase

from orgs.models import Organization
from terminal.models import Session, Task, Terminal
from terminal.runtime_stats import StatSerializer
from terminal.serializers import SessionDisplaySerializer, SessionSerializer
from terminal.tasks import clean_orphan_session
from users.models import User


class SessionLockTests(APITestCase):
    lock_url = '/api/v1/terminal/tasks/toggle-lock-session/'
    ticket_url = '/api/v1/terminal/tasks/toggle-lock-session-for-ticket/'

    def setUp(self) -> None:
        self.client.force_authenticate(User.objects.create_superuser(username='session-lock-admin'))

    def test_invalid_session_id_is_rejected_on_both_routes(self) -> None:
        for url in (self.lock_url, self.ticket_url):
            for value in ('bad', 'a' * 40, 'a' * 41):
                with self.subTest(url=url, session_id=value):
                    response = self.client.post(url, {'session_id': value, 'task_name': 'lock_session'}, format='json')
                    self.assertEqual(response.status_code, 400)
                    self.assertIn('session_id', response.data)
        self.assertFalse(Task.objects.exists())

    def test_valid_session_id_preserves_lookup_and_approval_checks(self) -> None:
        data = {'session_id': str(uuid4()), 'task_name': 'lock_session'}
        self.assertEqual(self.client.post(self.lock_url, data, format='json').json(), {'ok': []})
        self.assertEqual(self.client.post(self.ticket_url, data, format='json').status_code, 403)
        session = Session.objects.create(org_id=Organization.DEFAULT_ID)
        data['session_id'] = str(session.pk)
        with patch('terminal.api.session.task.is_session_approver', return_value=True):
            for url in (self.lock_url, self.ticket_url):
                with self.subTest(url=url):
                    response = self.client.post(url, data, format='json')
                    self.assertEqual(response.json(), {'ok': [str(session.pk)]})
        self.assertEqual(Task.objects.filter(name='lock_session', args=str(session.pk)).count(), 2)


@override_settings(CHANGE_SECRET_AFTER_SESSION_END=False)
class SessionCommandAmountTests(TestCase):
    def setUp(self) -> None:
        self.request = APIRequestFactory().patch('/')
        self.request.user = User.objects.create(username='command-reporter', is_service_account=True)
        terminal = Terminal.objects.create(name='command-reporter', user=self.request.user)
        self.session = Session.objects.create(terminal=terminal, org_id=Organization.DEFAULT_ID)

    def serializer(self, **data: object) -> SessionDisplaySerializer:
        return SessionDisplaySerializer(self.session, data=data, partial=True, context={'request': self.request})

    def test_completion_and_late_reports_use_component_total(self) -> None:
        for payload, expected in (
            ({'is_finished': True, 'command_amount': 0}, 0),
            ({'command_amount': 4}, 4),
            ({'command_amount': 2}, 4),
        ):
            serializer = self.serializer(**payload)
            self.assertTrue(serializer.is_valid(), serializer.errors)
            serializer.save()
            self.assertNotIn('command_amount', serializer.data)
            self.session.refresh_from_db()
            self.assertEqual(SessionDisplaySerializer(self.session).data['command_amount'], expected)
            self.assertEqual(self.session.has_command, expected > 0)

    def test_unreported_total_is_unknown_after_disconnect(self) -> None:
        self.assertEqual(SessionDisplaySerializer(self.session).data['command_amount'], 0)
        serializer = self.serializer(is_finished=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.session.refresh_from_db()
        with self.assertNumQueries(0):
            self.assertIsNone(self.session.command_amount)

    def test_heartbeat_only_updates_changed_totals_for_owned_sessions(self) -> None:
        terminal = self.session.terminal
        empty, other, closed = Session.objects.bulk_create([
            Session(terminal=terminal, org_id=Organization.DEFAULT_ID),
            Session(terminal=Terminal.objects.create(name='other'), org_id=Organization.DEFAULT_ID),
            Session(terminal=terminal, org_id=Organization.DEFAULT_ID, is_finished=True, cmd_amount=2),
        ])
        ids = [str(s.pk) for s in (self.session, empty, other, closed)]
        heartbeat = StatSerializer(data={
            'sessions': ids, 'command_amounts': dict(zip(ids, (3, 0, 99, 99))),
        })
        self.assertTrue(heartbeat.is_valid(), heartbeat.errors)
        with patch.object(Session, 'save', side_effect=AssertionError), self.assertNumQueries(2):
            heartbeat.save(terminal=terminal)
        self.assertTrue(empty.is_active())
        self.assertFalse(other.is_active())
        self.assertFalse(closed.is_active())
        with self.assertNumQueries(1):
            terminal.update_session_heartbeat([self.session.pk, empty.pk], {ids[0]: 1, ids[1]: 0})
        for session, expected in zip((self.session, empty, other, closed), (3, 0, -1, 99)):
            session.refresh_from_db()
            self.assertEqual(session.cmd_amount, expected)
        self.assertTrue(self.session.has_command)
        self.assertFalse(empty.has_command)

    def test_orphan_close_keeps_heartbeat_and_accepts_a_late_final_report(self) -> None:
        self.session.date_start = timezone.now() - timedelta(minutes=10)
        self.session.save(update_fields=['date_start'])
        sid = self.session.pk
        self.session.terminal.update_session_heartbeat([sid], {str(sid): 3})
        cache.delete(Session.ACTIVE_CACHE_KEY_PREFIX.format(sid))
        clean_orphan_session.run()
        self.session.refresh_from_db()
        self.assertTrue(self.session.is_finished)
        self.assertEqual(self.session.command_amount, 3)
        ended = self.session.date_end
        self.session.terminal.update_session_heartbeat([sid], {str(sid): 4})
        self.session.refresh_from_db()
        self.assertEqual(self.session.command_amount, 4)
        self.assertFalse(self.session.is_active())
        close = self.serializer(is_finished=True, date_end=timezone.now().isoformat(), command_amount=5)
        self.assertTrue(close.is_valid(), close.errors)
        with patch.object(Session, 'save', side_effect=AssertionError):
            close.save()
        self.session.terminal.update_session_heartbeat([sid], {str(sid): 4})
        self.session.refresh_from_db()
        self.assertEqual(self.session.date_end, ended)
        self.assertEqual(SessionDisplaySerializer(self.session).data['command_amount'], 5)

    def test_restart_can_report_before_or_after_cleanup_without_a_heartbeat(self) -> None:
        self.session.date_start = timezone.now() - timedelta(minutes=10)
        self.session.save(update_fields=['date_start'])
        for amount, expected, closed in ((3, 3, False), (5, 5, True), (5, 5, True), (2, 5, True)):
            if closed and not self.session.is_finished:
                clean_orphan_session.run()
            report = self.serializer(command_amount=amount)
            self.assertTrue(report.is_valid(), report.errors)
            with patch.object(Session, 'save', side_effect=AssertionError):
                report.save()
            self.session.refresh_from_db()
            self.assertFalse(self.session.is_active())
            self.assertEqual(self.session.is_finished, closed)
            self.assertEqual(self.session.command_amount, expected)
            self.assertTrue(self.session.has_command)

    def test_only_session_component_can_report_a_valid_total(self) -> None:
        self.assertFalse(self.serializer(is_finished=False, command_amount=1).is_valid())
        self.assertFalse(self.serializer(is_finished=True, command_amount=-1).is_valid())
        for user in (User(pk=self.request.user.pk), User(is_service_account=True)):
            self.request.user = user
            with self.assertRaises(PermissionDenied):
                self.serializer(command_amount=1).is_valid()


class NecSessionTests(SimpleTestCase):
    def test_only_live_desktops_can_be_monitored(self) -> None:
        for protocol in ('vnc', 'svnc'):
            session = Session(terminal=Terminal(type='nec'), protocol=protocol, login_from='VT')
            self.assertTrue(session.can_join)
            session.type = 'sftp'
            self.assertFalse(session.can_join)
            session.type, session.is_finished = 'normal', True
            self.assertFalse(session.can_join)


class DatabaseWorkbenchSessionTests(SimpleTestCase):
    def test_mysql_workbench_and_cli_capabilities(self):
        terminal = Terminal(type='koko')
        for session_type, can_join in (('normal', True), ('db_workbench', False)):
            with self.subTest(session_type=session_type):
                serializer = SessionSerializer(data={'type': session_type}, partial=True)
                self.assertTrue(serializer.is_valid(), serializer.errors)
                session = Session(
                    terminal=terminal, protocol='mysql', login_from='WT',
                    has_replay=True, **serializer.validated_data,
                )
                self.assertEqual(session.type, session_type)
                self.assertEqual(session.can_join, can_join)
                self.assertTrue(session.can_terminate)
                self.assertTrue(session.can_replay())
