import json
import uuid
from unittest.mock import patch

from django.test import Client, SimpleTestCase, TestCase
from rest_framework.test import APIRequestFactory

from acls.models import CommandFilterACL
from orgs.models import Organization
from terminal.api.session.command import InsecureCommandAlertAPI
from terminal.const import RiskLevelChoices
from terminal.serializers.command import InsecureCommandAlertSerializer
from users.models import User

ALERT_LOGGER = 'jumpserver.terminal.api.session.command'
ALERT_URL = '/api/v1/terminal/commands/insecure-command/'


def build_command(**kwargs):
    command = dict(
        user='tester', asset='test-asset', input='rm -rf /', output='done',
        session=str(uuid.uuid4()), org_id='', timestamp=1793865600,
        risk_level=RiskLevelChoices.accept,
        cmd_group=str(uuid.uuid4()), cmd_filter_acl=str(uuid.uuid4()),
    )
    command.update(kwargs)
    return command


class InsecureCommandAlertSerializerTests(SimpleTestCase):
    def test_missing_cmd_filter_acl_is_accepted(self):
        command = build_command()
        command.pop('cmd_filter_acl')
        serializer = InsecureCommandAlertSerializer(data=command)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIsNone(serializer.validated_data.get('cmd_filter_acl'))

    def test_invalid_cmd_filter_acl_is_rejected(self):
        serializer = InsecureCommandAlertSerializer(data=build_command(cmd_filter_acl='not-a-uuid'))
        self.assertFalse(serializer.is_valid())

    def test_invalid_cmd_group_is_rejected(self):
        serializer = InsecureCommandAlertSerializer(data=build_command(cmd_group='not-a-uuid'))
        self.assertFalse(serializer.is_valid())

    def test_invalid_session_is_rejected(self):
        serializer = InsecureCommandAlertSerializer(data=build_command(session='not-a-uuid'))
        self.assertFalse(serializer.is_valid())

    def test_full_payload_is_valid(self):
        serializer = InsecureCommandAlertSerializer(data=build_command())
        self.assertTrue(serializer.is_valid(), serializer.errors)


class InsecureCommandAlertAPITests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.org_id = Organization.DEFAULT_ID

    def post_commands(self, commands):
        view = InsecureCommandAlertAPI()
        request = self.factory.post('/', commands, format='json')
        return view.post(view.initialize_request(request))

    def create_acl_with_reviewer(self):
        acl = CommandFilterACL.objects.create(name='lil44-acl', org_id=self.org_id)
        reviewer = User.objects.create(username='lil44-reviewer', name='Reviewer')
        acl.reviewers.add(reviewer)
        return acl, reviewer

    def test_warning_with_deleted_acl_returns_ok_without_notification(self):
        command = build_command(risk_level=RiskLevelChoices.warning)
        with patch('terminal.api.session.command.CommandWarningMessage') as warning:
            with patch('terminal.api.session.command.CommandAlertMessage') as alert:
                response = self.post_commands([command])
        self.assertEqual(response.status_code, 200)
        warning.assert_not_called()
        alert.assert_not_called()

    def test_warning_without_acl_field_returns_ok_without_notification(self):
        command = build_command(risk_level=RiskLevelChoices.warning)
        command.pop('cmd_filter_acl')
        with patch('terminal.api.session.command.CommandWarningMessage') as warning:
            with patch('terminal.api.session.command.CommandAlertMessage') as alert:
                response = self.post_commands([command])
        self.assertEqual(response.status_code, 200)
        warning.assert_not_called()
        alert.assert_not_called()

    def test_reject_without_acl_still_publishes_alert(self):
        command = build_command(risk_level=RiskLevelChoices.reject)
        command.pop('cmd_filter_acl')
        with patch('terminal.api.session.command.CommandWarningMessage') as warning:
            with patch('terminal.api.session.command.CommandAlertMessage') as alert:
                response = self.post_commands([command])
        self.assertEqual(response.status_code, 200)
        alert.assert_called_once()
        warning.assert_not_called()

    def test_warning_with_existing_acl_notifies_reviewers(self):
        acl, reviewer = self.create_acl_with_reviewer()
        command = build_command(
            risk_level=RiskLevelChoices.warning, cmd_filter_acl=str(acl.id)
        )
        with patch('terminal.api.session.command.CommandWarningMessage') as warning:
            with patch('terminal.api.session.command.CommandAlertMessage') as alert:
                response = self.post_commands([command])
        self.assertEqual(response.status_code, 200)
        alert.assert_not_called()
        self.assertEqual(warning.call_count, 1)
        self.assertEqual(warning.call_args.args[0], reviewer)

    def test_deleted_acl_is_logged_for_operators(self):
        command = build_command(risk_level=RiskLevelChoices.warning)
        with patch('terminal.api.session.command.CommandWarningMessage'):
            with self.assertLogs(ALERT_LOGGER, level='WARNING'):
                response = self.post_commands([command])
        self.assertEqual(response.status_code, 200)

    def test_accept_level_publishes_nothing(self):
        with patch('terminal.api.session.command.CommandWarningMessage') as warning:
            with patch('terminal.api.session.command.CommandAlertMessage') as alert:
                response = self.post_commands([build_command()])
        self.assertEqual(response.status_code, 200)
        warning.assert_not_called()
        alert.assert_not_called()

    def test_mixed_batch_keeps_processing_after_a_missing_acl(self):
        acl, reviewer = self.create_acl_with_reviewer()
        orphan = build_command(risk_level=RiskLevelChoices.warning)
        known = build_command(
            risk_level=RiskLevelChoices.warning, cmd_filter_acl=str(acl.id)
        )
        rejected = build_command(risk_level=RiskLevelChoices.reject)
        with patch('terminal.api.session.command.CommandWarningMessage') as warning:
            with patch('terminal.api.session.command.CommandAlertMessage') as alert:
                response = self.post_commands([orphan, known, rejected])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(warning.call_count, 1)
        self.assertEqual(warning.call_args.args[0], reviewer)
        self.assertEqual(alert.call_count, 1)


class InsecureCommandAlertEndpointTests(TestCase):
    """Exercise the endpoint through its URL and middleware to assert the real status code."""

    def setUp(self):
        self.admin = User.objects.create(
            username='lil44-admin', name='Admin',
            is_superuser=True, is_staff=True,
        )
        self.client = Client()
        self.client.force_login(self.admin)

    def post_payload(self, command):
        return self.client.post(
            ALERT_URL, data=json.dumps([command]), content_type='application/json'
        )

    def test_deleted_acl_returns_ok_over_http(self):
        command = build_command(risk_level=RiskLevelChoices.warning)
        with patch('terminal.api.session.command.CommandWarningMessage') as warning:
            response = self.post_payload(command)
        self.assertEqual(response.status_code, 200, response.content)
        warning.assert_not_called()

    def test_missing_acl_returns_ok_over_http(self):
        command = build_command(risk_level=RiskLevelChoices.warning)
        command.pop('cmd_filter_acl')
        with patch('terminal.api.session.command.CommandWarningMessage') as warning:
            response = self.post_payload(command)
        self.assertEqual(response.status_code, 200, response.content)
        warning.assert_not_called()
