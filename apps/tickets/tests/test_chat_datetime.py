from datetime import UTC, datetime
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from tickets.chat import delivery
from tickets.models import ApprovalTask


class ChatDatetimeTests(SimpleTestCase):
    def test_only_ticket_timestamps_are_converted_to_the_active_timezone(self) -> None:
        task = Mock(spec=ApprovalTask)
        ticket = task.node_instance.instance.ticket
        ticket.title = 'Test'
        ticket.org_name = 'Test'
        ticket.date_created = datetime(2026, 12, 17, 18, 30, 25, tzinfo=UTC)
        ticket.comment = '2026-12-17T18:28:05Z'
        items = [
            {'name': 'apply_date_start', 'title': 'Start', 'value': '2026-12-18T03:30:25+08:00'},
            {'name': 'apply_date_expired', 'title': 'End', 'value': '2026-12-17T20:30:25Z'},
            {'name': 'apply_login_datetime', 'title': 'Login', 'value': '2026-12-17T21:30:25.123456+00:00'},
            {'name': 'session_date_start', 'title': 'Replay', 'value': '2026-12-17T22:30:25+00:00'},
            {'name': 'apply_run_command', 'title': 'Command', 'value': '2026-12-17T18:15:00Z'},
        ]
        with timezone.override('Asia/Kathmandu'), patch.object(delivery, 'TicketAppliedToAssigneeMessage') as notice:
            notice.return_value.spec_items = items
            _, details, _ = delivery.card_content(task)
        self.assertIn('2026-12-18 00:15\n', details)
        self.assertIn('Start: 2026-12-18 01:15', details)
        self.assertIn('End: 2026-12-18 02:15', details)
        self.assertIn('Login: 2026-12-18 03:15', details)
        self.assertIn('Replay: 2026-12-18 04:15', details)
        self.assertIn('Command: 2026-12-17T18:15:00Z', details)
        self.assertIn(ticket.comment, details)
        self.assertEqual(items[0]['value'], '2026-12-18T03:30:25+08:00')

    def test_naive_and_invalid_historical_timestamps(self) -> None:
        self.assertEqual(delivery._card_datetime('2026-12-17T12:34:56'), '2026-12-17 12:34')
        self.assertEqual(delivery._card_datetime('2026-02-30T12:34:56Z'), '2026-02-30T12:34:56Z')
