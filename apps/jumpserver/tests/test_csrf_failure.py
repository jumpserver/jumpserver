from urllib.parse import parse_qs, urlsplit

from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import translation

from jumpserver.views.other import csrf_failure


class CsrfFailureRedirectTests(SimpleTestCase):
    def reason_query(self, reason: str) -> str:
        request = RequestFactory().post('/core/auth/login/')
        response = csrf_failure(request, reason=reason)
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlsplit(response.url).query)['csrf_reason'][0]

    def test_cookie_failures_keep_the_cookie_guidance(self):
        for reason in (
            'CSRF cookie not set.',
            'CSRF cookie has incorrect length.',
            'CSRF cookie has invalid characters.',
        ):
            with self.subTest(reason=reason):
                self.assertEqual(self.reason_query(reason), 'cookie')

    def test_token_failures_ask_for_a_refresh(self):
        for reason in (
            'CSRF token missing.',
            'CSRF token from POST incorrect.',
            'CSRF token from POST has incorrect length.',
            'CSRF token from POST has invalid characters.',
            "CSRF token from the 'X-CSRFToken' HTTP header incorrect.",
        ):
            with self.subTest(reason=reason):
                self.assertEqual(self.reason_query(reason), 'token')

    def test_origin_failures_stay_on_the_origin_guidance(self):
        for reason in (
            'Origin checking failed - https://evil.example does not match any trusted origins.',
            'Referer checking failed - no Referer.',
        ):
            with self.subTest(reason=reason):
                self.assertEqual(self.reason_query(reason), 'origin')


class LoginCsrfMessageTests(TestCase):
    def page(self, reason: str):
        with translation.override('en'):
            return self.client.get(reverse('authentication:login'), {
                'csrf_failure': '1', 'admin': '1', 'csrf_reason': reason,
            })

    def test_token_failure_tells_the_user_to_refresh(self):
        response = self.page('token')
        self.assertContains(response, 'The login form has expired. Refresh the page and try again.')
        self.assertNotContains(response, 'SESSION_COOKIE_DOMAIN')

    def test_cookie_failure_keeps_the_domain_guidance(self):
        response = self.page('cookie')
        self.assertContains(response, 'SESSION_COOKIE_DOMAIN')
        self.assertNotContains(response, 'The login form has expired.')

    def test_rejected_login_token_redirects_to_refresh_guidance(self):
        client = Client(enforce_csrf_checks=True)
        client.get(reverse('authentication:login'), {'admin': '1'})
        response = client.post(
            reverse('authentication:login'),
            {
                'username': 'admin', 'password': 'wrong', 'admin': '1',
                'csrfmiddlewaretoken': 'not-the-real-token',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('csrf_reason=token', response['Location'])
