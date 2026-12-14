from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from notifications.models import MessageContent
from notifications.serializers.site_msgs import MessageContentSerializer
from perms.notifications import AssetPermissionWillExpireSoonUserMsg
from users.notifications import PasswordExpirationReminderMsg, UserExpirationReminderMsg


@override_settings(TIME_ZONE='Europe/Berlin')
class ExpirationReminderTests(SimpleTestCase):
    def setUp(self) -> None:
        expiry = datetime.fromisoformat('2026-12-19T16:00:00+00:00')
        self.user = SimpleNamespace(name='Test', email='user@example.org', date_expired=expiry,
                                    date_password_expired=expiry)
        self.permission = SimpleNamespace(name='Grant', org=SimpleNamespace(name='Org'), date_expired=expiry)

    def test_same_site_message_is_localized_each_time_it_is_read(self) -> None:
        reminders = (
            UserExpirationReminderMsg(self.user),
            PasswordExpirationReminderMsg(self.user),
            AssetPermissionWillExpireSoonUserMsg(self.user, self.permission),
        )
        with patch('tickets.plugins.apply_asset.reapply.renewal_links', return_value=[]):
            for reminder in reminders:
                with self.subTest(reminder=type(reminder).__name__):
                    html = reminder.get_site_msg_msg()['message']
                    content = MessageContent(message=html)
                    with timezone.override('Asia/Shanghai'):
                        local = MessageContentSerializer(content).data['message']
                        self.assertIn('2026-12-20 00:00:00', local)
                        self.assertNotIn('2026-12-19 17:00', local)
                    with timezone.override('America/New_York'):
                        self.assertIn('2026-12-19 11:00:00', MessageContentSerializer(content).data['message'])
                    self.assertEqual(content.message, html)

    def test_external_channels_show_server_offset_at_expiry(self) -> None:
        self.user.date_expired = datetime.fromisoformat('2026-07-19T16:00:00+00:00')
        reminder = UserExpirationReminderMsg(self.user)
        with timezone.override('Asia/Shanghai'), patch('notifications.notifications.get_login_title', return_value=''):
            for channel in (reminder.get_email_msg, reminder.get_dingtalk_msg, reminder.get_wecom_msg):
                with self.subTest(channel=channel.__name__):
                    self.assertIn('2026-07-19 18:00:00 UTC+02:00', channel()['message'])

    def test_legacy_and_unrelated_times_are_not_reinterpreted(self) -> None:
        for html in (
            '<p>2026-12-19 17:00:00</p>',
            '<time datetime="2026-12-19T17:00:00+01:00">2026-12-19 17:00:00</time>',
            '<time class="jms-expiry" datetime="invalid">2026-12-19 17:00:00</time>',
            '<time class="jms-expiry" datetime="2026-12-19T17:00:00">2026-12-19 17:00:00</time>',
        ):
            with self.subTest(html=html), timezone.override('Asia/Shanghai'):
                self.assertEqual(MessageContentSerializer.get_message(MessageContent(message=html)).strip(),
                                 '2026-12-19 17:00:00')
