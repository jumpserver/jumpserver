from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from assets.models import Asset, Platform
from authentication.models import ConnectionToken
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from terminal.models import Session
from users.models import User


INVALID_UUIDS = (
    'not-a-uuid',
    'zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz',
    '12345678-1234-1234-1234-123456789012-extra',
)


class SmartEndpointUUIDParamsTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.objects.create(name='Smart Endpoint Org')
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(
            username='smart-endpoint-user',
            name='Smart Endpoint User',
            email='smart-endpoint-user@example.com',
        )
        self.org.add_member(self.user, role=BuiltinRole.org_user.get_role())
        self.platform = Platform.objects.create(
            name='Smart Endpoint Linux',
            category='host',
            type='linux',
        )
        self.asset = Asset.objects.create(
            name='smart-endpoint-asset',
            address='192.0.2.60',
            platform=self.platform,
        )
        self.session = Session.objects.create(
            user=str(self.user),
            user_id=str(self.user.pk),
            asset=str(self.asset),
            asset_id=str(self.asset.pk),
            date_start=timezone.now(),
            org_id=str(self.org.id),
        )
        self.token = ConnectionToken.objects.create(
            user=self.user,
            asset=self.asset,
            account='root',
            protocol='ssh',
            connect_method='web_cli',
        )
        self.api_client = APIClient(raise_request_exception=False)
        self.api_client.force_authenticate(user=self.user)
        self.url = '/api/v1/terminal/endpoints/smart/'

    def test_invalid_or_missing_asset_and_session_id_return_404(self) -> None:
        for param in ('asset_id', 'session_id'):
            for bad_id in (*INVALID_UUIDS, str(uuid4())):
                with self.subTest(param=param, value=bad_id):
                    response = self.api_client.get(self.url, {param: bad_id, 'protocol': 'ssh'})
                    self.assertEqual(response.status_code, 404, response.content)

    def test_invalid_or_unknown_token_falls_back_to_other_params_or_default(self) -> None:
        for token_value in (*INVALID_UUIDS, str(uuid4())):
            with self.subTest(mode='default', token=token_value):
                response = self.api_client.get(self.url, {'token': token_value, 'protocol': 'ssh'})
                self.assertEqual(response.status_code, 200, response.content)

            with self.subTest(mode='fallback_valid_asset', token=token_value):
                response = self.api_client.get(
                    self.url,
                    {'token': token_value, 'asset_id': str(self.asset.id), 'protocol': 'ssh'},
                )
                self.assertEqual(response.status_code, 200, response.content)

            with self.subTest(mode='fallback_invalid_asset', token=token_value):
                response = self.api_client.get(
                    self.url,
                    {'token': token_value, 'asset_id': 'not-a-uuid', 'protocol': 'ssh'},
                )
                self.assertEqual(response.status_code, 404, response.content)

    def test_valid_asset_session_and_token_return_200(self) -> None:
        for params in (
            {'protocol': 'ssh'},
            {'asset_id': str(self.asset.id), 'protocol': 'ssh'},
            {'session_id': str(self.session.id), 'protocol': 'ssh'},
            {'token': str(self.token.id), 'protocol': 'ssh'},
            {'token': self.token.id.hex, 'protocol': 'ssh'},
        ):
            with self.subTest(params=params):
                response = self.api_client.get(self.url, params)
                self.assertEqual(response.status_code, 200, response.content)

    def test_anonymous_valid_token_without_asset_and_invalid_asset_id_returns_404(self) -> None:
        token_without_asset = ConnectionToken.objects.create(
            user=self.user,
            asset=None,
            account='root',
            protocol='ssh',
            connect_method='web_cli',
        )
        anon_client = APIClient(raise_request_exception=False)
        with patch.object(ConnectionToken, 'is_valid', return_value=True):
            response = anon_client.get(
                self.url,
                {'token': str(token_without_asset.id), 'asset_id': 'not-a-uuid', 'protocol': 'ssh'},
            )
        self.assertEqual(response.status_code, 404, response.content)
