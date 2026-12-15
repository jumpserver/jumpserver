from datetime import timedelta
from unittest.mock import Mock, patch

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from audits.api import MyLoginLogViewSet
from audits.models import UserLoginLog
from authentication.api.temp_token import TempTokenViewSet
from authentication.models import TempToken
from users.filters import UserFilter
from users.models import User


class UsernameIdentityTests(TestCase):
    upper: User
    lower: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.upper, cls.lower = User.objects.bulk_create([
            User(username='Alice', email='upper@example.invalid'),
            User(username='alice', email='lower@example.invalid'),
        ])

    def test_exact_lookup_and_unique_index_agree(self) -> None:
        for user in (self.upper, self.lower):
            self.assertEqual(User.objects.get_by_natural_key(user.username), user)
        with self.assertRaises(User.DoesNotExist):
            User.objects.get_by_natural_key('ALICE')
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.bulk_create([User(username='Alice', email='duplicate@example.invalid')])

    def test_list_filters_still_support_case_insensitive_search(self) -> None:
        users = User.objects.filter(pk__in=[self.upper.pk, self.lower.pk])
        result = UserFilter(data={'username': 'ALICE'}, queryset=users)
        self.assertCountEqual(result.qs, [self.upper, self.lower])
        for lookup, value in [('icontains', 'LIC'), ('istartswith', 'AL'), ('iendswith', 'CE')]:
            with self.subTest(lookup=lookup):
                self.assertEqual(users.filter(**{f'username__{lookup}': value}).count(), 2)

    def test_blocked_filter_matches_lowercase_cache_keys(self) -> None:
        users = User.objects.filter(pk__in=[self.upper.pk, self.lower.pk])
        with patch('users.utils.LoginBlockUtil.get_blocked_usernames', return_value=['alice']):
            self.assertEqual(UserFilter(data={'is_login_blocked': 'true'}, queryset=users).qs.count(), 2)
            self.assertFalse(UserFilter(data={'is_login_blocked': 'false'}, queryset=users).qs.exists())

    def test_temporary_tokens_are_scoped_to_exact_username(self) -> None:
        view = TempTokenViewSet()
        for user in (self.upper, self.lower):
            TempToken.objects.create(
                username=user.username, secret='test', date_expired=timezone.now() + timedelta(minutes=5),
            )
        for user in (self.upper, self.lower):
            view.request = Mock(user=user)
            self.assertEqual(view.get_queryset().get().user, user)

    def test_personal_login_history_matches_only_exact_identities(self) -> None:
        names = ['Alice', 'alice', 'Old name(Alice)', 'Old name(alice)', 'Name(Alice)(other)']
        UserLoginLog.objects.bulk_create([
            UserLoginLog(username=name, ip='127.0.0.1', type='W') for name in names
        ])
        view = MyLoginLogViewSet()
        for user in (self.upper, self.lower):
            view.request = Mock(user=user)
            self.assertCountEqual(
                view.get_queryset().values_list('username', flat=True),
                [user.username, f'Old name({user.username})'],
            )
