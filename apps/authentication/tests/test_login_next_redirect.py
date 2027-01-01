from typing import Any
from unittest.mock import patch

from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from authentication.const import AUTH_SESSION_NEXT_URL_KEY, USER_LOGIN_GUARD_VIEW_REDIRECT_FIELD
from authentication.decorators import (
    post_save_next_to_session_if_guard_redirect,
    pre_save_next_to_session,
    redirect_to_pre_save_next_after_auth,
)
from authentication.mixins import AuthMixin
from common.sdk.im.wecom import wecom_tool
from jumpserver.views.index import IndexView
from users.models import User
from users.utils import redirect_user_first_login_or_index


def _attach_session(request: HttpRequest, data: dict[str, Any] | None = None) -> SessionStore:
    session = SessionStore()
    if data:
        session.update(data)
    request.session = session
    return session


@override_settings(ALLOWED_HOSTS=['testserver'])
class RedirectNextCleanupUnitTests(SimpleTestCase):
    def setUp(self) -> None:
        self.factory = RequestFactory()

    def test_index_keeps_first_login_setup_and_lands_in_luna(self) -> None:
        request = self.factory.get('/')
        request.user = User(is_first_login=True)
        self.assertEqual(IndexView().get(request).url, '/ui/#/profile/improvement')
        request.user.is_first_login = False
        self.assertEqual(IndexView().get(request).url, '/luna/')

    def test_redirect_user_first_login_or_index_consumes_session_next(self) -> None:
        request = self.factory.get('/core/auth/login/guard/')
        session = _attach_session(request, {'next': '/core/auth/profile/mfa/'})

        self.assertEqual(redirect_user_first_login_or_index(request, 'next'), '/core/auth/profile/mfa/')
        self.assertNotIn('next', session)
        self.assertEqual(redirect_user_first_login_or_index(request, 'next'), reverse('index'))

    def test_redirect_user_first_login_or_index_prefers_request_next_and_clears_session(self) -> None:
        request = self.factory.get('/core/auth/login/guard/', {'next': '/ui/#/workbench/home'})
        session = _attach_session(request, {'next': '/core/auth/profile/mfa/'})

        self.assertEqual(redirect_user_first_login_or_index(request, 'next'), '/ui/#/workbench/home')
        self.assertNotIn('next', session)

    def test_pre_save_next_clears_stale_session_key_when_absent(self) -> None:
        class DummyView:
            @pre_save_next_to_session()
            def get(self, request: HttpRequest) -> HttpResponse:
                return HttpResponse('ok')

        view = DummyView()
        request_with_next = self.factory.get('/core/auth/oauth2/login/', {'next': '/ui/#/users'})
        session = _attach_session(request_with_next)
        view.get(request_with_next)
        self.assertEqual(session[AUTH_SESSION_NEXT_URL_KEY], '/ui/#/users')

        request_without_next = self.factory.get('/core/auth/oauth2/login/')
        session[USER_LOGIN_GUARD_VIEW_REDIRECT_FIELD] = '/ui/'
        request_without_next.session = session
        view.get(request_without_next)
        self.assertNotIn(AUTH_SESSION_NEXT_URL_KEY, session)
        self.assertNotIn(USER_LOGIN_GUARD_VIEW_REDIRECT_FIELD, session)

    def test_post_save_next_moves_auth_next_url_to_guard_redirect_field(self) -> None:
        guard_url = reverse('authentication:login-guard')

        class DummyCallbackView:
            @post_save_next_to_session_if_guard_redirect
            def get(self, request: HttpRequest) -> HttpResponse:
                return HttpResponseRedirect(guard_url)

        request = self.factory.get('/core/auth/wecom/qr/login/callback/')
        session = _attach_session(request, {AUTH_SESSION_NEXT_URL_KEY: '/core/auth/profile/mfa/'})

        DummyCallbackView().get(request)

        self.assertNotIn(AUTH_SESSION_NEXT_URL_KEY, session)
        self.assertEqual(session[USER_LOGIN_GUARD_VIEW_REDIRECT_FIELD], '/core/auth/profile/mfa/')

    def test_post_save_next_clears_stale_guard_next_when_auth_next_url_is_absent(self) -> None:
        guard_url = reverse('authentication:login-guard')

        class DummyCallbackView:
            @post_save_next_to_session_if_guard_redirect
            def get(self, request: HttpRequest) -> HttpResponse:
                return HttpResponseRedirect(guard_url)

        request = self.factory.get('/core/auth/wecom/qr/login/callback/')
        session = _attach_session(request, {USER_LOGIN_GUARD_VIEW_REDIRECT_FIELD: '/ui/'})

        DummyCallbackView().get(request)

        self.assertNotIn(USER_LOGIN_GUARD_VIEW_REDIRECT_FIELD, session)

    def test_redirect_to_pre_save_next_pops_root_next_after_auth(self) -> None:
        class DummyCallbackView:
            @redirect_to_pre_save_next_after_auth
            def get(self, request: HttpRequest) -> HttpResponse:
                return HttpResponseRedirect('/ui/')

        request = self.factory.get('/core/auth/oauth2/callback/')
        request.user = User(username='oauth_tester')
        session = _attach_session(request, {AUTH_SESSION_NEXT_URL_KEY: '/'})

        response = DummyCallbackView().get(request)

        self.assertEqual(response['Location'], '/ui/')
        self.assertNotIn(AUTH_SESSION_NEXT_URL_KEY, session)


@override_settings(
    ALLOWED_HOSTS=['testserver'],
    SECURITY_LOGIN_CAPTCHA_ENABLED=False,
    SECURITY_LOGIN_CAPTCHA_ALWAYS_REQUIRED=False,
    SECURITY_MFA_AUTH=0,
)
class LoginNextRedirectFlowTests(TestCase):
    def setUp(self) -> None:
        self.login_url = reverse('authentication:login')
        self.guard_url = reverse('authentication:login-guard')
        self.target_url = reverse('authentication:user-mfa-setting')
        self.password = 'ChangeMe!123456'
        self.user = User.objects.create(
            username='next_redirect_tester',
            name='Next Redirect Tester',
            email='next_redirect_tester@example.com',
            need_update_password=False,
        )
        self.user.set_password(self.password)
        self.user.save(update_fields=['password'])

    def _prime_pre_auth_session(self) -> None:
        session = self.client.session
        session.update({
            'auth_password': 1,
            'user_id': str(self.user.pk),
            'auth_backend': settings.AUTH_BACKEND_MODEL,
        })
        session.save()

    def test_revisiting_login_after_next_redirect_goes_to_index(self) -> None:
        response = self.client.get(self.login_url, {'next': self.target_url})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session.get('next'), self.target_url)

        login_post = self.client.post(
            f'{self.login_url}?next={self.target_url}',
            {'username': self.user.username, 'password': self.password},
        )
        self.assertEqual(login_post.status_code, 302)
        self.assertTrue(login_post['Location'].startswith(self.guard_url))

        with patch.object(AuthMixin, 'send_auth_signal'):
            guard_response = self.client.get(login_post['Location'])
        self.assertRedirects(guard_response, self.target_url, fetch_redirect_response=False)
        self.assertNotIn('next', self.client.session)

        revisit_response = self.client.get(self.login_url)
        self.assertRedirects(revisit_response, reverse('index'), fetch_redirect_response=False)

    def test_authenticated_login_visit_with_next_does_not_persist_next(self) -> None:
        self.client.force_login(self.user)

        first_response = self.client.get(self.login_url, {'next': self.target_url})
        self.assertRedirects(first_response, self.target_url, fetch_redirect_response=False)
        self.assertNotIn('next', self.client.session)

        second_response = self.client.get(self.login_url)
        self.assertRedirects(second_response, reverse('index'), fetch_redirect_response=False)

    def test_plain_login_after_abandoned_next_redirects_to_index(self) -> None:
        self.client.get(self.login_url, {'next': self.target_url})
        self.assertEqual(self.client.session.get('next'), self.target_url)

        self.client.get(self.login_url)
        self.assertNotIn('next', self.client.session)

        self._prime_pre_auth_session()
        with patch.object(AuthMixin, 'send_auth_signal'):
            guard_response = self.client.get(self.guard_url)
        self.assertRedirects(guard_response, reverse('index'), fetch_redirect_response=False)

    def test_switching_from_login_with_next_to_wecom_qr_login_respects_qr_next(self) -> None:
        wecom_id = 'wecom_next_redirect_tester'
        self.user.wecom_id = wecom_id
        self.user.save(update_fields=['wecom_id'])
        qr_login_url = reverse('authentication:wecom-qr-login')
        qr_callback_url = reverse('authentication:wecom-qr-login-callback')
        stale_next = '/ui/'

        class _StubWeComClient:
            def __init__(self, **kwargs: Any) -> None:
                pass

            def get_user_id_by_code(self, code: str | None) -> tuple[str, dict[str, Any]]:
                return wecom_id, {}

        for qr_params, expected_redirect in (
            ({}, reverse('index')),
            ({'next': self.target_url}, self.target_url),
        ):
            with self.subTest(qr_params=qr_params):
                self.client.logout()
                self.client.get(self.login_url, {'next': stale_next})
                self.assertEqual(self.client.session.get('next'), stale_next)

                qr_response = self.client.get(qr_login_url, qr_params)
                self.assertEqual(qr_response.status_code, 302)
                self.assertNotIn('next', self.client.session)
                state = self.client.session[wecom_tool.WECOM_STATE_SESSION_KEY]

                with (
                    patch('common.sdk.im.wecom.WeCom', _StubWeComClient),
                    patch.object(AuthMixin, 'send_auth_signal'),
                ):
                    callback_response = self.client.get(
                        qr_callback_url, {'code': 'test-code', 'state': state},
                    )
                    self.assertEqual(callback_response.status_code, 302)
                    self.assertTrue(callback_response['Location'].startswith(self.guard_url))
                    guard_response = self.client.get(callback_response['Location'])

                self.assertRedirects(guard_response, expected_redirect, fetch_redirect_response=False)
                self.assertNotIn('next', self.client.session)
                self.assertNotIn(AUTH_SESSION_NEXT_URL_KEY, self.client.session)
