from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from users.models import User
from users.tasks import check_user_expired


@override_settings(
    USER_EXPIRED_FIRST_NOTICE_DAYS=5,
    USER_EXPIRED_DAILY_NOTICE_DAYS=5,
)
class CheckUserExpiredTest(SimpleTestCase):
    @patch('users.tasks.UserExpirationReminderMsg')
    @patch('users.tasks._iter_user_batches')
    @patch('users.tasks.User.get_nature_users')
    def test_notifies_expiring_users_regardless_of_source(
        self, get_nature_users, iter_user_batches, reminder_msg,
    ):
        qs = get_nature_users.return_value
        qs.filter.return_value = qs
        qs.only.return_value = qs

        expiring_at = timezone.now() + timedelta(days=3)
        local_user = SimpleNamespace(
            id='local-id', name='Local', username='local_user',
            source=User.Source.local.value, is_active=True,
            is_valid=True, date_expired=expiring_at,
        )
        openid_user = SimpleNamespace(
            id='openid-id', name='OpenID', username='openid_user',
            source=User.Source.openid.value, is_active=True,
            is_valid=True, date_expired=expiring_at,
        )
        iter_user_batches.return_value = [[local_user, openid_user]]
        reminder_instance = Mock()
        reminder_msg.return_value = reminder_instance

        check_user_expired()

        first_filter_kwargs = qs.filter.call_args_list[0].kwargs
        self.assertEqual(first_filter_kwargs, {'is_active': True})
        self.assertNotIn('source', first_filter_kwargs)
        self.assertEqual(
            [call.args[0] for call in reminder_msg.call_args_list],
            [local_user, openid_user],
        )
        self.assertEqual(reminder_instance.publish_async.call_count, 2)
