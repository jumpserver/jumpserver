from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.http import HttpRequest
from django.test import TestCase
from django.utils import timezone

from authentication.backends.drf import SignatureAuthentication
from authentication.models import AccessKey
from users.models import User


class SignatureQueryTests(TestCase):
    def setUp(self) -> None:
        self.user = User(username='signature-query', name='Reader', email='signature-query@example.invalid')
        User.objects.bulk_create([self.user])
        self.key = AccessKey(user=self.user, ip_group=['192.0.2.1'])
        AccessKey.objects.bulk_create([self.key])
        self.backend = SignatureAuthentication()
        self.request = HttpRequest()
        self.enterContext(patch('authentication.backends.drf.get_request_ip_or_data', return_value='192.0.2.1'))

    def test_lookup_joins_user_and_policy_is_read_independently(self) -> None:
        with self.assertNumQueries(1):
            user, secret = self.backend.fetch_user_data(str(self.key.pk))
        self.assertEqual(user, self.user)
        self.assertEqual(secret, self.key.secret)
        self.assertEqual(self.backend.access_key, self.key)
        with self.assertNumQueries(1) as queries:
            self.assertTrue(self.backend.is_ip_allow(str(self.key.pk), self.request))
        self.assertNotIn('secret', queries[0]['sql'].lower())
        AccessKey.objects.filter(pk=self.key.pk).update(ip_group=['192.0.2.2'])
        self.assertFalse(self.backend.is_ip_allow(str(self.key.pk), self.request))
        self.assertFalse(self.backend.is_ip_allow(uuid4(), self.request))

    def test_inactive_key_and_inactive_or_expired_user_are_rejected(self) -> None:
        AccessKey.objects.filter(pk=self.key.pk).update(is_active=False)
        self.assertEqual(self.backend.fetch_user_data(self.key.pk), (None, None))
        AccessKey.objects.filter(pk=self.key.pk).update(is_active=True)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.backend.fetch_user_data(self.key.pk), (None, None))
        User.objects.filter(pk=self.user.pk).update(is_active=True, date_expired=timezone.now() - timedelta(days=1))
        self.assertEqual(self.backend.fetch_user_data(self.key.pk), (None, None))
        self.assertEqual(self.backend.fetch_user_data(uuid4()), (None, None))
