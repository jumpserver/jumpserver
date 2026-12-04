from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from accounts.models import VerifyAccountAutomation
from accounts.serializers import (
    PingAutomationListSerializer,
    PingAutomationSerializer,
    VerifyAccountAutomationListSerializer,
    VerifyAccountAutomationSerializer,
)
from assets.automations.ping.manager import PingManager
from assets.models import PingAutomation
from orgs.models import Organization
from orgs.utils import set_current_org
from users.models import User


class ConnectivityNotificationSerializerTests(SimpleTestCase):
    def test_detail_serializers_accept_recipients(self):
        for serializer_class in (
            VerifyAccountAutomationSerializer,
            PingAutomationSerializer,
        ):
            field = serializer_class().fields['recipients']
            self.assertFalse(field.required)
            self.assertEqual(str(field.label), 'Recipient')

    def test_list_serializers_do_not_return_recipients(self):
        for serializer_class in (
            VerifyAccountAutomationListSerializer,
            PingAutomationListSerializer,
        ):
            self.assertNotIn('recipients', serializer_class().fields)


class ConnectivityNotificationSnapshotTests(TestCase):
    def setUp(self):
        Organization.expire_orgs_mapping()
        self.org = Organization.default()
        set_current_org(self.org)
        self.user = User.objects.create_user(
            username='connectivity-recipient',
            email='connectivity@example.com',
            name='Connectivity recipient',
            password='password',
        )

    def test_automations_snapshot_recipients(self):
        automations = [
            PingAutomation.objects.create(
                name='ping-notification', org_id=self.org.id
            ),
            VerifyAccountAutomation.objects.create(
                name='verify-notification', org_id=self.org.id
            ),
        ]
        for automation in automations:
            automation.recipients.add(self.user)
            self.assertEqual(
                automation.to_attr_json()['recipients'],
                [str(self.user.id)],
            )

    def test_ping_report_is_sent_to_snapshot_recipients(self):
        automation = PingAutomation.objects.create(
            name='ping-report', org_id=self.org.id
        )
        automation.recipients.add(self.user)
        execution = automation.execution_model.objects.create(
            automation=automation,
            type='ping',
            snapshot=automation.to_attr_json(),
        )
        manager = PingManager(execution)
        with patch.object(manager, 'gen_report', return_value='<html></html>'), \
                patch('assets.automations.base.manager.transform',
                      side_effect=lambda report, **kwargs: report), \
                patch('assets.automations.base.manager.send_mail_async') as send:
            manager.send_report_if_need()

        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], [self.user.email])
