from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from rest_framework.test import APIClient, APIRequestFactory

from assets.models import Asset, Platform
from authentication.models import ConnectionToken
from authentication.permissions import IsValidUserOrConnectionToken
from orgs.models import Organization
from orgs.utils import tmp_to_org
from settings.api.public import PublicSettingApi
from users.models import User


INVALID_TOKENS = (
    'not-a-uuid',
    '',
    'zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz',
    '12345678-1234-1234-1234-123456789012-extra',
)

TOKEN_PROTECTED_URLS = (
    '/api/v1/settings/public/',
    '/api/v1/settings/server-info/',
    '/api/v1/users/profile/',
    '/api/v1/terminal/endpoints/smart/',
)


class ConnectionTokenPermissionTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.objects.create(name='Token Perm Org')
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(
            username='token-perm-user',
            name='Token Perm User',
            email='token-perm-user@example.com',
        )
        self.platform = Platform.objects.create(
            name='Token Perm Linux',
            category='host',
            type='linux',
        )
        self.asset = Asset.objects.create(
            name='token-perm-asset',
            address='192.0.2.50',
            platform=self.platform,
        )
        self.token = ConnectionToken.objects.create(
            user=self.user,
            asset=self.asset,
            account='root',
            protocol='ssh',
            connect_method='web_cli',
        )
        self.api_client = APIClient(raise_request_exception=False)

    def test_anonymous_invalid_or_unknown_token_returns_401(self) -> None:
        for url in TOKEN_PROTECTED_URLS:
            for token_value in (*INVALID_TOKENS, str(uuid4())):
                with self.subTest(url=url, token=token_value):
                    response = self.api_client.get(url, {'token': token_value, 'protocol': 'ssh'})
                    self.assertEqual(response.status_code, 401, response.content)

    def test_anonymous_valid_token_allows_safe_requests(self) -> None:
        safe_token_urls = (
            '/api/v1/settings/server-info/',
            '/api/v1/users/profile/',
            '/api/v1/terminal/endpoints/smart/',
        )
        permission = IsValidUserOrConnectionToken()
        public_view = PublicSettingApi()
        factory = APIRequestFactory()
        with patch.object(ConnectionToken, 'is_valid', return_value=True):
            for token_value in (str(self.token.id), self.token.id.hex):
                with self.subTest(check='permission', token=token_value):
                    django_request = factory.get('/api/v1/settings/public/', {'token': token_value})
                    drf_request = public_view.initialize_request(django_request)
                    self.assertTrue(permission.has_permission(drf_request, public_view))

                for url in safe_token_urls:
                    with self.subTest(url=url, token=token_value):
                        response = self.api_client.get(url, {'token': token_value, 'protocol': 'ssh'})
                        self.assertEqual(response.status_code, 200, response.content)

            profile_response = self.api_client.get(
                '/api/v1/users/profile/',
                {'token': str(self.token.id)},
            )
            self.assertEqual(profile_response.status_code, 200, profile_response.content)
            self.assertEqual(profile_response.json()['username'], self.user.username)
