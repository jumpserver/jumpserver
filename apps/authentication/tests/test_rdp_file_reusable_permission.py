from collections.abc import Iterable
from datetime import timedelta
from unittest.mock import Mock, PropertyMock, patch

from django.http import HttpResponse
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from authentication.api.connection_token import ConnectionTokenViewSet
from authentication.models import ConnectionToken
from rbac.permissions import RBACPermission
from terminal.connect_methods import NativeClient
from users.models import User


class RDPFileReusablePermissionTests(SimpleTestCase):
    def setUp(self) -> None:
        self.factory = APIRequestFactory()
        self.view = ConnectionTokenViewSet.as_view({
            'get': 'get_rdp_file',
            'post': 'get_rdp_file',
        })

    def _make_user(self) -> User:
        return User(
            username='rdp-user',
            is_active=True,
            date_expired=timezone.now() + timedelta(days=1),
        )

    def _make_token(self, user: User) -> tuple[ConnectionToken, Mock]:
        now = timezone.now()
        token = ConnectionToken(
            user=user,
            protocol='rdp',
            connect_method=NativeClient.mstsc,
            is_reusable=False,
            date_created=now,
            date_expired=now + timedelta(seconds=300),
        )
        token.is_valid = Mock(return_value=True)
        save_mock = Mock()
        token.save = save_mock
        return token, save_mock

    def _request_rdp_file(
        self,
        method: str,
        user: User,
        perms: Iterable[str],
        token: ConnectionToken,
        query: str = '',
    ) -> tuple[HttpResponse, Mock]:
        path = f'/api/v1/authentication/connection-token/{token.id}/rdp-file/{query}'
        request = getattr(self.factory, method)(path)
        force_authenticate(request, user=user)
        rdp_info_mock = Mock(return_value=('rdp-user-win', 'full address:s:127.0.0.1:3389\n'))
        with (
            patch.object(User, 'is_superuser', new_callable=PropertyMock, return_value=False),
            patch.object(User, 'perms', new_callable=PropertyMock, return_value=list(perms)),
            patch.object(ConnectionTokenViewSet, 'get_object', return_value=token),
            patch.object(ConnectionTokenViewSet, 'get_rdp_file_info', rdp_info_mock),
        ):
            response = self.view(request, pk=str(token.id))
        return response, rdp_info_mock

    @override_settings(CONNECTION_TOKEN_REUSABLE=True, CONNECTION_TOKEN_REUSABLE_EXPIRATION=2592000)
    def test_reusable_rdp_file_requires_reuse_permission(self) -> None:
        user = self._make_user()
        perms = ('authentication.add_connectiontoken',)
        for method in ('get', 'post'):
            for query in ('?reusable=true', '?reusable=1'):
                with self.subTest(method=method, query=query):
                    token, save_mock = self._make_token(user)
                    original_expired = token.date_expired

                    response, rdp_info_mock = self._request_rdp_file(method, user, perms, token, query)

                    self.assertEqual(response.status_code, 403)
                    self.assertFalse(token.is_reusable)
                    self.assertEqual(token.date_expired, original_expired)
                    save_mock.assert_not_called()
                    rdp_info_mock.assert_not_called()

    @override_settings(CONNECTION_TOKEN_REUSABLE=False, CONNECTION_TOKEN_REUSABLE_EXPIRATION=2592000)
    def test_reusable_rdp_file_rejected_when_global_setting_disabled(self) -> None:
        user = self._make_user()
        perms = (
            'authentication.add_connectiontoken',
            'authentication.reuse_connectiontoken',
        )
        for method in ('get', 'post'):
            with self.subTest(method=method):
                token, save_mock = self._make_token(user)
                original_expired = token.date_expired

                response, rdp_info_mock = self._request_rdp_file(method, user, perms, token, '?reusable=true')

                self.assertEqual(response.status_code, 403)
                self.assertFalse(token.is_reusable)
                self.assertEqual(token.date_expired, original_expired)
                save_mock.assert_not_called()
                rdp_info_mock.assert_not_called()

    @override_settings(CONNECTION_TOKEN_REUSABLE=True, CONNECTION_TOKEN_REUSABLE_EXPIRATION=2592000)
    def test_reusable_rdp_file_succeeds_with_setting_and_reuse_permission(self) -> None:
        user = self._make_user()
        perms = (
            'authentication.add_connectiontoken',
            'authentication.reuse_connectiontoken',
        )
        for method in ('get', 'post'):
            with self.subTest(method=method):
                token, save_mock = self._make_token(user)
                expected_expired = token.date_created + timedelta(seconds=2592000)

                response, rdp_info_mock = self._request_rdp_file(method, user, perms, token, '?reusable=true')

                self.assertEqual(response.status_code, 200)
                self.assertTrue(token.is_reusable)
                self.assertEqual(token.date_expired, expected_expired)
                save_mock.assert_called_once_with(update_fields=['is_reusable', 'date_expired'])
                rdp_info_mock.assert_called_once_with(token)
                expected_suffix = f"-{expected_expired.strftime('%Y%m%d_%H%M%S')}.rdp"
                self.assertTrue(response['Content-Disposition'].endswith(expected_suffix))

    def test_non_reusable_rdp_file_succeeds_without_reuse_permission(self) -> None:
        user = self._make_user()
        perms = ('authentication.add_connectiontoken',)
        for global_enabled in (False, True):
            for query in ('', '?reusable=false'):
                with (
                    self.subTest(global_enabled=global_enabled, query=query),
                    override_settings(CONNECTION_TOKEN_REUSABLE=global_enabled),
                ):
                    token, save_mock = self._make_token(user)
                    original_expired = token.date_expired

                    response, rdp_info_mock = self._request_rdp_file('get', user, perms, token, query)

                    self.assertEqual(response.status_code, 200)
                    self.assertFalse(token.is_reusable)
                    self.assertEqual(token.date_expired, original_expired)
                    save_mock.assert_not_called()
                    rdp_info_mock.assert_called_once_with(token)
                    self.assertEqual(
                        response['Content-Disposition'],
                        "attachment; filename*=UTF-8''rdp-user-win.rdp",
                    )

    def test_rbac_mapping_distinguishes_rdp_file_and_reuse(self) -> None:
        perms_map = RBACPermission().get_rbac_perms(ConnectionTokenViewSet(), ConnectionToken)
        self.assertEqual(perms_map['get_rdp_file'], 'authentication.add_connectiontoken')
        self.assertEqual(perms_map['reuse'], 'authentication.reuse_connectiontoken')
