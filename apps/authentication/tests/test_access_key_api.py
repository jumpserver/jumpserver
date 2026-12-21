from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from authentication.models import AccessKey
from users.models import User


@override_settings(SECURITY_VIEW_AUTH_NEED_MFA=False)
class AccessKeyCreateApiTests(APITestCase):
    url = reverse('api-auth:access-key-list')

    def setUp(self) -> None:
        self.user = User.objects.create(username='access-key-creator', name='Access Key Creator')
        self.user.system_roles.add_role_system_user()
        self.client.force_authenticate(self.user)

    def test_create_persists_ip_group_and_active_flag(self) -> None:
        response = self.client.post(
            self.url, {'ip_group': ['203.0.113.0/24'], 'is_active': False}, format='json',
        )

        self.assertEqual(response.status_code, 201, response.data)
        key = AccessKey.objects.get(pk=response.data['id'])
        self.assertEqual(key.ip_group, ['203.0.113.0/24'])
        self.assertFalse(key.is_active)
        self.assertEqual(response.data['ip_group'], ['203.0.113.0/24'])
        self.assertFalse(response.data['is_active'])

    def test_create_defaults_to_all_ips_and_active(self) -> None:
        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 201, response.data)
        key = AccessKey.objects.get(pk=response.data['id'])
        self.assertEqual(key.ip_group, ['*'])
        self.assertTrue(key.is_active)

    def test_create_form_request_defaults_to_active(self) -> None:
        response = self.client.post(self.url, {}, format='multipart')

        self.assertEqual(response.status_code, 201, response.data)
        key = AccessKey.objects.get(pk=response.data['id'])
        self.assertTrue(key.is_active)

    def test_create_form_request_honors_explicit_inactive(self) -> None:
        response = self.client.post(self.url, {'is_active': 'false'}, format='multipart')

        self.assertEqual(response.status_code, 201, response.data)
        key = AccessKey.objects.get(pk=response.data['id'])
        self.assertFalse(key.is_active)

    def test_create_form_request_with_format_query_uses_create_serializer(self) -> None:
        response = self.client.post(f'{self.url}?format=json', {}, format='multipart')

        self.assertEqual(response.status_code, 201, response.data)
        key = AccessKey.objects.get(pk=response.data['id'])
        self.assertTrue(key.is_active)
        self.assertEqual(response.data['secret'], key.secret)

    def test_create_generates_secret_server_side(self) -> None:
        response = self.client.post(self.url, {'secret': 'client-chosen'}, format='json')

        self.assertEqual(response.status_code, 201, response.data)
        key = AccessKey.objects.get(pk=response.data['id'])
        self.assertNotEqual(key.secret, 'client-chosen')
        self.assertEqual(len(key.secret), 36)
        self.assertEqual(response.data['secret'], key.secret)
