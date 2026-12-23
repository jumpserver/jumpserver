from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.test import TestCase, override_settings

from orgs.utils import tmp_to_root_org
from users.filters import UserFilter
from users.models import User

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=dt_timezone.utc)
# username: (days since the password was last updated, source, system admin)
USERS: dict[str, tuple[int | None, str, bool]] = {
    'local-old': (91, User.Source.local, False),
    'local-recent': (10, User.Source.local, False),
    'local-at-cutoff': (90, User.Source.local, False),
    'ldap-old': (400, User.Source.ldap, False),
    'no-date': (None, User.Source.local, False),
    'admin-old': (31, User.Source.local, True),
    'admin-recent': (10, User.Source.local, True),
    'admin-at-cutoff': (30, User.Source.local, True),
    'ldap-admin-old': (400, User.Source.ldap, True),
}


@override_settings(SECURITY_PASSWORD_EXPIRATION_TIME=90, SECURITY_PASSWORD_EXPIRATION_TIME_ADMIN=30)
class PasswordExpiredFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        for username, (days, source, admin) in USERS.items():
            user = User.objects.create(username=username, email=f'{username}@example.invalid', source=source)
            date = None if days is None else NOW - timedelta(days=days)
            User.objects.filter(pk=user.pk).update(date_password_last_updated=date)
            if admin:
                user.system_roles.add_role_system_admin()

    def results(self) -> tuple[set[str], set[str]]:
        users = User.objects.filter(username__in=USERS)
        with tmp_to_root_org(), patch('django.utils.timezone.now', return_value=NOW):
            expired, not_expired = (
                UserFilter(data={'is_password_expired': value}, queryset=users).qs.values_list('username', flat=True)
                for value in ('true', 'false')
            )
            return set(expired), set(not_expired)

    def test_only_local_users_past_their_interval_are_expired(self) -> None:
        expired, _ = self.results()
        self.assertEqual(expired, {'local-old', 'admin-old'})

    def test_results_are_mutually_exclusive_and_complete(self) -> None:
        expired, not_expired = self.results()
        self.assertFalse(expired & not_expired)
        self.assertEqual(expired | not_expired, set(USERS))

    def test_users_without_a_date_are_not_expired(self) -> None:
        expired, not_expired = self.results()
        self.assertNotIn('no-date', expired)
        self.assertIn('no-date', not_expired)

    def test_filter_agrees_with_the_user_model(self) -> None:
        expired, _ = self.results()
        with tmp_to_root_org(), patch('django.utils.timezone.now', return_value=NOW):
            for user in User.objects.filter(username__in=USERS).exclude(username='no-date'):
                with self.subTest(user=user.username):
                    self.assertEqual(user.password_has_expired, user.username in expired)
