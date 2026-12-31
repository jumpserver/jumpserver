import base64
import hashlib
from unittest.mock import PropertyMock, patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core import signing
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from oauth2_provider.models import get_grant_model

from authentication.backends.oauth2_provider.utils import get_or_create_jumpserver_client_application
from authentication.mixins import AuthMixin
from common.sessions import LOGIN_POLICY_KEY, SessionSaveMixin
from users.models import User


@override_settings(
    ALLOWED_HOSTS=['testserver'], USE_X_FORWARDED_HOST=True,
    SECURITY_LOGIN_CAPTCHA_ALWAYS_REQUIRED=False, SECURITY_MFA_AUTH=0,
    # Other OAuth tests use a different validator. Rebuild the provider for
    # both endpoints so authorization and token exchange use the real policy.
    OAUTH2_PROVIDER={**settings.OAUTH2_PROVIDER, 'ALWAYS_RELOAD_OAUTHLIB_CORE': True},
)
class LockedDesktopAuthorizationTests(TestCase):
    def setUp(self) -> None:
        self.password = 'Desktop-test-only-12345!'
        self.user = User.objects.create(
            username='reauth_test', name='Desktop Reauth', email='reauth@example.org', need_update_password=False,
            password=make_password(self.password),
        )
        self.url = reverse('authentication:oauth2-provider:authorize')
        self.verifier = 'a' * 50
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b'=')
        self.params = {
            'client_id': get_or_create_jumpserver_client_application().client_id,
            'response_type': 'code', 'redirect_uri': 'jms2://auth/callback', 'scope': 'write read',
            'state': 'desktop-test_A-b', 'code_challenge': challenge.decode(),
            'code_challenge_method': 'S256', 'client_login_policy_version': '1',
        }
        self.client = Client(HTTP_X_FORWARDED_HOST='testserver', HTTP_X_JMS_CHECK_SESSION_LOCK='1')
        self.client.force_login(self.user, backend=settings.AUTH_BACKEND_MODEL)
        self.lock(True)

    def lock(self, locked: bool) -> None:
        session = self.client.session
        assert isinstance(session, SessionSaveMixin)
        with session.control():
            session.set_locked(locked, session.login_policy['state_version'])

    def prompt(self) -> str:
        response = self.client.get(self.url, self.params, HTTP_ACCEPT='text/html')
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'authentication/client_reauth.html')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertContains(response, 'csrfmiddlewaretoken')
        self.assertTrue(self.client.session[LOGIN_POLICY_KEY]['locked'])
        self.assertFalse(get_grant_model().objects.exists())
        return response.context['client_reauth']

    def test_fresh_login_then_original_callback_and_pkce_exchange(self) -> None:
        previous = self.client.session
        assert previous.session_key
        ticket = self.prompt()
        self.assertEqual(previous.session_key, self.client.session.session_key)
        self.assertEqual(self.client.get('/api/v1/users/profile/').status_code, 423)
        response = self.client.post(self.url, {'client_reauth': ticket})
        self.assertEqual(response.status_code, 302)
        login = response['Location']
        self.assertEqual(urlsplit(login).path, reverse('authentication:login'))
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertNotIn('auth_mfa', self.client.session)
        self.assertFalse(previous.exists(previous.session_key))
        self.assertFalse(get_grant_model().objects.exists())
        self.assertEqual(self.client.get(login).status_code, 200)
        result = self.client.post(login, {'username': self.user.username, 'password': self.password})
        self.assertEqual(urlsplit(result['Location']).path, reverse('authentication:login-guard'))
        with patch.object(AuthMixin, 'send_auth_signal'):
            guard = self.client.get(result['Location'])
        resumed = guard['Location']
        self.assertEqual(urlsplit(resumed).path, self.url)
        self.assertEqual(parse_qs(urlsplit(resumed).query), {k: [v] for k, v in self.params.items()})
        self.assertFalse(self.client.session[LOGIN_POLICY_KEY]['locked'])
        self.assertNotEqual(previous.session_key, self.client.session.session_key)
        callback = urlsplit(self.client.get(resumed)['Location'])
        self.assertEqual(callback._replace(query='').geturl(), self.params['redirect_uri'])
        params = parse_qs(callback.query)
        self.assertEqual(params['state'], [self.params['state']])
        token = self.client.post(reverse('authentication:oauth2-provider:token'), {
            'grant_type': 'authorization_code', 'client_id': self.params['client_id'],
            'redirect_uri': self.params['redirect_uri'], 'code': params['code'][0],
            'code_verifier': self.verifier,
        })
        self.assertEqual(token.status_code, 200, token.json().get('error'))
        self.assertIn('client_login_session', token.json())
        self.lock(True)
        self.assertEqual(self.client.get('/api/v1/users/profile/').status_code, 423)

    def test_reject_stale_confirmation_even_after_relocking(self) -> None:
        ticket = self.prompt()
        self.lock(False)
        self.assertEqual(self.client.post(self.url, {'client_reauth': ticket}).status_code, 409)
        self.assertFalse(self.client.session[LOGIN_POLICY_KEY]['locked'])
        self.lock(True)
        self.assertEqual(self.client.post(self.url, {'client_reauth': ticket}).status_code, 409)
        self.assertTrue(self.client.session[LOGIN_POLICY_KEY]['locked'])
        self.assertFalse(get_grant_model().objects.exists())

    def test_expired_prompt_keeps_the_lock(self) -> None:
        with patch.object(signing.TimestampSigner, 'timestamp', return_value='1'):
            ticket = self.prompt()
        self.assertEqual(self.client.post(self.url, {'client_reauth': ticket}).status_code, 409)
        self.assertTrue(self.client.session[LOGIN_POLICY_KEY]['locked'])
        self.assertFalse(get_grant_model().objects.exists())

    @override_settings(SECURITY_MFA_IN_LOGIN_PAGE=False)
    def test_previous_mfa_does_not_satisfy_new_login(self) -> None:
        session = self.client.session
        session.update({'auth_mfa': 1, 'auth_mfa_username': self.user.username})
        session.save()
        login = self.client.post(self.url, {'client_reauth': self.prompt()})['Location']
        self.client.get(login)
        response = self.client.post(login, {'username': self.user.username, 'password': self.password})
        with patch.object(User, 'mfa_enabled', new_callable=PropertyMock, return_value=True):
            guard = self.client.get(response['Location'])
        self.assertEqual(urlsplit(guard['Location']).path, reverse('authentication:login-mfa'))
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertFalse(get_grant_model().objects.exists())

    def test_confirmation_requires_original_session_csrf_and_untampered_form(self) -> None:
        ticket = self.prompt()
        checked = Client(enforce_csrf_checks=True)
        checked.cookies.update(self.client.cookies)
        rejected = checked.post(self.url, {'client_reauth': ticket})
        self.assertEqual(rejected.status_code, 302)
        self.assertIn('csrf_failure=1', rejected['Location'])
        for data in [
            {'client_reauth': ticket + 'x'}, {'client_reauth': ticket, 'allow': 'yes'},
            {'client_reauth': ticket, 'next': 'https://example.org'}, {'client_reauth': [ticket, ticket]},
        ]:
            self.assertEqual(self.client.post(self.url, data).status_code, 409)
        self.assertTrue(self.client.session[LOGIN_POLICY_KEY]['locked'])
        self.client.logout()
        self.client.force_login(self.user, backend=settings.AUTH_BACKEND_MODEL)
        self.lock(True)
        self.assertEqual(self.client.post(self.url, {'client_reauth': ticket}).status_code, 409)
        self.assertTrue(self.client.session[LOGIN_POLICY_KEY]['locked'])
        self.assertFalse(get_grant_model().objects.exists())

    def test_browser_confirmation_with_csrf_is_single_use(self) -> None:
        checked = Client(enforce_csrf_checks=True, HTTP_X_FORWARDED_HOST='testserver')
        checked.cookies.update(self.client.cookies)
        prompt = checked.get(self.url, self.params, HTTP_ACCEPT='text/html,application/xhtml+xml')
        data = {
            'client_reauth': prompt.context['client_reauth'],
            'csrfmiddlewaretoken': str(prompt.context['csrf_token']),
        }
        login = checked.post(self.url, data)
        self.assertEqual(login.status_code, 302)
        self.assertIn('next=', login['Location'])
        self.assertNotIn('_auth_user_id', checked.session)
        self.assertEqual(checked.post(self.url, data).status_code, 409)
        self.assertFalse(get_grant_model().objects.exists())

    def test_invalid_and_noninteractive_requests_still_cannot_authorize(self) -> None:
        for change in [
            {'client_id': 'not-the-desktop-client'}, {'redirect_uri': 'https://example.org/'},
            {'code_challenge_method': 'plain'}, {'code_challenge': ''}, {'state': ''},
            {'state': ['first', 'second']}, {'scope': 'unknown-scope'}, {'prompt': 'none'},
        ]:
            with self.subTest(change=change):
                response = self.client.get(self.url, {**self.params, **change}, HTTP_ACCEPT='text/html')
                self.assertEqual(response.status_code, 423)
        for accept in ('application/json', '*/*'):
            self.assertEqual(self.client.get(self.url, self.params, HTTP_ACCEPT=accept).status_code, 423)
        self.assertEqual(self.client.post(self.url, {**self.params, 'allow': 'yes'}).status_code, 423)
        self.assertTrue(self.client.session[LOGIN_POLICY_KEY]['locked'])
        self.assertFalse(get_grant_model().objects.exists())
