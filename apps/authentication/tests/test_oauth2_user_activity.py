import uuid
from collections.abc import Iterable
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from authentication.api.client_login_session import ClientSessionControlAuthentication
from authentication.backends.drf import OAuth2Authentication
from authentication.models.client_login_session import ClientLoginSession
from authentication.services.client_login_session import (
    ClientSessionExpired,
    ClientSessionLocked,
)
from users.models import User
from users.tasks import check_unused_users

Application = apps.get_model('oauth2_provider', 'Application')
AccessToken = apps.get_model('oauth2_provider', 'AccessToken')
RefreshToken = apps.get_model('oauth2_provider', 'RefreshToken')


def run_user_activity_now(users: Iterable[Any] = ()) -> None:
    from authentication.backends.drf import update_user_last_used

    update_user_last_used(users=tuple(users))


class OAuth2UserActivityTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create(username='oauth2-user', name='OAuth2 User')
        self.application = Application.objects.create(
            name='oauth2-app',
            client_id=uuid.uuid4().hex,
            client_secret='',
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_PASSWORD,
            user=self.user,
        )
        self.token = AccessToken.objects.create(
            user=self.user,
            application=self.application,
            token=uuid.uuid4().hex,
            expires=timezone.now() + timedelta(hours=1),
            scope='read write',
        )

    def build_request(
        self, token: Any = None, path: str = '/api/v1/assets/assets/'
    ) -> Request:
        token_value = token.token if token is not None else self.token.token
        return APIView().initialize_request(
            APIRequestFactory().get(
                path, HTTP_AUTHORIZATION='Bearer %s' % token_value
            )
        )

    def create_desktop_client_session(
        self, user: User | None = None, *, is_locked: bool = False, expired: bool = False
    ) -> tuple[Any, Any, ClientLoginSession]:
        user = user or self.user
        client_app = Application.objects.create(
            name=settings.OAUTH2_PROVIDER_JUMPSERVER_CLIENT_NAME,
            client_id=uuid.uuid4().hex,
            client_secret='',
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='jms2://auth/callback',
        )
        access_token = AccessToken.objects.create(
            user=user,
            application=client_app,
            token=uuid.uuid4().hex,
            expires=timezone.now() + timedelta(hours=1),
            scope='read write',
        )
        family = uuid.uuid4()
        RefreshToken.objects.create(
            user=user,
            application=client_app,
            token=uuid.uuid4().hex,
            access_token=access_token,
            token_family=family,
        )
        now = timezone.now()
        session = ClientLoginSession.objects.create(
            user=user,
            application=client_app,
            token_family=family,
            authenticated_at=now - timedelta(hours=2),
            expires_at=now - timedelta(minutes=1) if expired else now + timedelta(hours=2),
            is_locked=is_locked,
        )
        return client_app, access_token, session

    def authenticate(
        self,
        auth_cls: type[OAuth2Authentication] = OAuth2Authentication,
        token: Any = None,
        path: str = '/api/v1/assets/assets/',
    ) -> tuple[tuple[Any, Any] | None, MagicMock, MagicMock]:
        with patch('authentication.backends.drf.update_token_last_used.delay') as token_activity:
            with patch(
                'authentication.backends.drf.update_user_last_used.delay',
                side_effect=run_user_activity_now,
            ) as user_activity:
                result = auth_cls().authenticate(self.build_request(token=token, path=path))
        return result, user_activity, token_activity

    def test_oauth2_authentication_records_user_activity(self) -> None:
        result, user_activity, _ = self.authenticate()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result[0], self.user)
        user_activity.assert_called_once_with(users=(self.user.id,))

    def test_oauth2_authentication_still_records_token_activity(self) -> None:
        _, _, token_activity = self.authenticate()
        token_activity.assert_called_once_with(tokens=(self.token,))

    def test_oauth2_authentication_does_not_touch_last_login(self) -> None:
        self.authenticate()
        self.user.refresh_from_db()
        self.assertIsNone(self.user.last_login)

    def test_oauth2_authentication_does_not_record_activity_when_token_is_invalid(self) -> None:
        request = APIView().initialize_request(
            APIRequestFactory().get(
                '/api/v1/assets/assets/',
                HTTP_AUTHORIZATION='Bearer %s' % uuid.uuid4().hex,
            )
        )
        with patch('authentication.backends.drf.update_token_last_used.delay') as token_activity:
            with patch('authentication.backends.drf.update_user_last_used.delay') as user_activity:
                result = OAuth2Authentication().authenticate(request)
        self.assertIsNone(result)
        user_activity.assert_not_called()
        token_activity.assert_not_called()

    def test_userless_token_still_records_token_activity(self) -> None:
        application = Application.objects.create(
            name='oauth2-service-app',
            client_id=uuid.uuid4().hex,
            client_secret='service-secret',
            hash_client_secret=False,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_CLIENT_CREDENTIALS,
        )
        token = AccessToken.objects.create(
            user=None,
            application=application,
            token=uuid.uuid4().hex,
            expires=timezone.now() + timedelta(hours=1),
            scope='read write',
        )
        result, user_activity, token_activity = self.authenticate(token=token)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsNone(result[0])
        token_activity.assert_called_once_with(tokens=(token,))
        user_activity.assert_not_called()

    def test_inactive_user_token_does_not_record_user_activity(self) -> None:
        self.user.is_active = False
        self.user.save(update_fields=('is_active',))
        _, user_activity, token_activity = self.authenticate()
        user_activity.assert_not_called()
        token_activity.assert_called_once_with(tokens=(self.token,))

    def test_expired_user_token_does_not_record_user_activity(self) -> None:
        self.user.date_expired = timezone.now() - timedelta(days=1)
        self.user.save(update_fields=('date_expired',))
        _, user_activity, token_activity = self.authenticate()
        user_activity.assert_not_called()
        token_activity.assert_called_once_with(tokens=(self.token,))

    def test_desktop_client_api_call_records_user_and_token_activity(self) -> None:
        _, token, _ = self.create_desktop_client_session()
        result, user_activity, token_activity = self.authenticate(token=token)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result[0], self.user)
        user_activity.assert_called_once_with(users=(self.user.id,))
        token_activity.assert_called_once_with(tokens=(token,))

    def test_locked_desktop_client_business_api_does_not_record_activity(self) -> None:
        _, token, _ = self.create_desktop_client_session(is_locked=True)
        with patch('authentication.backends.drf.update_token_last_used.delay') as token_activity:
            with patch('authentication.backends.drf.update_user_last_used.delay') as user_activity:
                with self.assertRaises(ClientSessionLocked):
                    OAuth2Authentication().authenticate(self.build_request(token=token))
        user_activity.assert_not_called()
        token_activity.assert_not_called()

    def test_locked_desktop_client_bootstrap_does_not_record_user_activity(self) -> None:
        _, token, _ = self.create_desktop_client_session(is_locked=True)
        result, user_activity, token_activity = self.authenticate(
            token=token, path='/api/v1/users/profile/'
        )
        self.assertIsNotNone(result)
        user_activity.assert_not_called()
        token_activity.assert_called_once_with(tokens=(token,))

    def test_client_session_control_auth_does_not_record_user_activity(self) -> None:
        for is_locked in (False, True):
            with self.subTest(is_locked=is_locked):
                _, token, _ = self.create_desktop_client_session(is_locked=is_locked)
                result, user_activity, token_activity = self.authenticate(
                    auth_cls=ClientSessionControlAuthentication,
                    token=token,
                    path='/api/v1/authentication/client-login-session/status/',
                )
                self.assertIsNotNone(result)
                user_activity.assert_not_called()
                token_activity.assert_called_once_with(tokens=(token,))

    def test_expired_desktop_client_session_does_not_record_activity(self) -> None:
        _, token, _ = self.create_desktop_client_session(expired=True)
        with patch('authentication.backends.drf.update_token_last_used.delay') as token_activity:
            with patch('authentication.backends.drf.update_user_last_used.delay') as user_activity:
                with self.assertRaises(ClientSessionExpired):
                    OAuth2Authentication().authenticate(self.build_request(token=token))
        user_activity.assert_not_called()
        token_activity.assert_not_called()


class UnusedUserTaskTests(TestCase):
    def setUp(self) -> None:
        self.application = Application.objects.create(
            name='oauth2-unused-check-app',
            client_id=uuid.uuid4().hex,
            client_secret='oauth2-test-secret',
            hash_client_secret=False,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_PASSWORD,
        )

    def create_stale_user(self, username: str) -> User:
        stale = timezone.now() - timedelta(days=90)
        user = User.objects.create(username=username, name=username)
        User.objects.filter(id=user.id).update(
            date_joined=stale, last_login=stale, date_api_key_last_used=stale
        )
        return User.objects.get(id=user.id)

    def issue_token(self, user: User) -> Any:
        return AccessToken.objects.create(
            user=user,
            application=self.application,
            token=uuid.uuid4().hex,
            expires=timezone.now() + timedelta(hours=1),
            scope='read write',
        )

    def oauth2_api_call(self, token: Any) -> None:
        request = APIView().initialize_request(
            APIRequestFactory().get(
                '/api/v1/assets/assets/', HTTP_AUTHORIZATION='Bearer %s' % token.token
            )
        )
        with patch('authentication.backends.drf.update_token_last_used.delay'):
            with patch(
                'authentication.backends.drf.update_user_last_used.delay',
                side_effect=run_user_activity_now,
            ):
                OAuth2Authentication().authenticate(request)

    @override_settings(SECURITY_UNCOMMON_USERS_TTL=30)
    def test_stale_user_without_activity_is_disabled(self) -> None:
        user = self.create_stale_user('oauth2-stale-user')
        check_unused_users()
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    @override_settings(SECURITY_UNCOMMON_USERS_TTL=30)
    def test_active_oauth2_user_is_not_disabled(self) -> None:
        user = self.create_stale_user('oauth2-active-user')
        self.oauth2_api_call(self.issue_token(user))
        user.refresh_from_db()
        self.assertIsNotNone(user.date_api_key_last_used)
        assert user.date_api_key_last_used is not None
        self.assertGreater(
            user.date_api_key_last_used, timezone.now() - timedelta(days=30)
        )
        check_unused_users()
        user.refresh_from_db()
        self.assertTrue(user.is_active)

    @override_settings(SECURITY_UNCOMMON_USERS_TTL=30)
    def test_refresh_token_grant_does_not_count_as_activity(self) -> None:
        user = self.create_stale_user('oauth2-refresh-user')
        access_token = self.issue_token(user)
        refresh_token = RefreshToken.objects.create(
            user=user,
            application=self.application,
            token=uuid.uuid4().hex,
            access_token=access_token,
        )
        before = User.objects.get(id=user.id)
        with patch(
            'authentication.backends.drf.update_user_last_used.delay',
            side_effect=run_user_activity_now,
        ) as user_activity:
            response = Client().post(reverse('authentication:oauth2-provider:token'), {
                'grant_type': 'refresh_token',
                'refresh_token': refresh_token.token,
                'client_id': self.application.client_id,
                'client_secret': self.application.client_secret,
            })
        self.assertEqual(response.status_code, 200, response.content)
        user_activity.assert_not_called()
        after = User.objects.get(id=user.id)
        self.assertEqual(after.date_api_key_last_used, before.date_api_key_last_used)
        self.assertEqual(after.last_login, before.last_login)
        check_unused_users()
        user.refresh_from_db()
        self.assertFalse(user.is_active)
