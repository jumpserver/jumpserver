from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext as _

from common.auth.cache import PASSWORD_PREVIEW_KEY, PASSWORD_PREVIEW_VERIFIED_KEY


class ForgotPasswordTokenFlowTests(TestCase):
    previewing_url: str
    forgot_url: str
    send_code_url: str
    token: str

    def setUp(self) -> None:
        self.previewing_url = reverse('authentication:forgot-previewing')
        self.forgot_url = reverse('authentication:forgot-password')
        self.send_code_url = reverse('api-auth:reset-password-code')
        self.token = 'A' * 36
        cache.delete(PASSWORD_PREVIEW_KEY.format(token=self.token))
        cache.delete(PASSWORD_PREVIEW_VERIFIED_KEY.format(token=self.token))

    def tearDown(self) -> None:
        cache.delete(PASSWORD_PREVIEW_KEY.format(token=self.token))
        cache.delete(PASSWORD_PREVIEW_VERIFIED_KEY.format(token=self.token))

    def seed_preview(self, username: str = 'forgot_user', phone: str = '') -> None:
        cache.set(
            PASSWORD_PREVIEW_KEY.format(token=self.token),
            {'username': username, 'phone': phone},
            300,
        )

    def test_send_code_api_returns_json_error_when_preview_token_expired(self) -> None:
        with translation.override('en'):
            expected_error = _('Token invalid or expired')
            # Browsers already have a session from the forgot-password page.
            self.client.get(self.forgot_url)
            self.assertIn(settings.SESSION_COOKIE_NAME, self.client.cookies)
            response = self.client.post(
                f'{self.send_code_url}?token={self.token}',
                {'form_type': 'email', 'email': 'forgot_user@example.com', 'sms': ''},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 400)
            payload: dict[str, Any] = response.json()
            self.assertEqual(payload['code'], 'token_invalid')
            self.assertEqual(payload['error'], expected_error)
            self.assertEqual(payload['redirect_url'], self.previewing_url)

            previewing = self.client.get(self.previewing_url)
            self.assertContains(previewing, expected_error)

            # Error notice is consumed once and does not linger on refresh.
            reloaded = self.client.get(self.previewing_url)
            self.assertNotContains(reloaded, expected_error)

    def test_send_code_api_without_session_does_not_create_one(self) -> None:
        response = self.client.post(
            f'{self.send_code_url}?token={self.token}',
            {'form_type': 'email', 'email': 'forgot_user@example.com', 'sms': ''},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)

    def test_get_forgot_without_token_redirects_silently_to_previewing(self) -> None:
        with translation.override('en'):
            expected_error = _('Token invalid or expired')
            response = self.client.get(self.forgot_url)
            self.assertRedirects(response, self.previewing_url, fetch_redirect_response=False)

            previewing = self.client.get(self.previewing_url)
            self.assertNotContains(previewing, expected_error)

    def test_get_forgot_with_expired_token_redirects_and_shows_error(self) -> None:
        with translation.override('en'):
            expected_error = _('Token invalid or expired')
            response = self.client.get(f'{self.forgot_url}?token={self.token}')
            self.assertRedirects(response, self.previewing_url, fetch_redirect_response=False)

            previewing = self.client.get(self.previewing_url)
            self.assertContains(previewing, expected_error)

    def test_get_forgot_with_empty_token_redirects_and_shows_error(self) -> None:
        with translation.override('en'):
            expected_error = _('Token invalid or expired')
            response = self.client.get(f'{self.forgot_url}?token=')
            self.assertRedirects(response, self.previewing_url, fetch_redirect_response=False)

            previewing = self.client.get(self.previewing_url)
            self.assertContains(previewing, expected_error)

    def test_post_forgot_with_expired_token_redirects_and_shows_error(self) -> None:
        with translation.override('en'):
            expected_error = _('Token invalid or expired')
            valid_len_code = '0' * settings.SMS_CODE_LENGTH
            too_long_code = '0' * (settings.SMS_CODE_LENGTH + 4)
            for code in (valid_len_code, too_long_code):
                with self.subTest(code=code):
                    response = self.client.post(
                        f'{self.forgot_url}?token={self.token}',
                        {'form_type': 'email', 'email': 'forgot_user@example.com', 'code': code},
                    )
                    self.assertRedirects(response, self.previewing_url, fetch_redirect_response=False)
                    previewing = self.client.get(self.previewing_url)
                    self.assertContains(previewing, expected_error)

    def test_exceeding_verify_attempts_redirects_with_reason(self) -> None:
        self.seed_preview()
        code = '0' * settings.SMS_CODE_LENGTH
        data = {'form_type': 'email', 'email': 'forgot_user@example.com', 'code': code}

        with translation.override('en'):
            expected_error = _('Verification code has been used more than 3 times, please re-verify')
            for _attempt in range(3):
                response = self.client.post(f'{self.forgot_url}?token={self.token}', data)
                self.assertEqual(response.status_code, 200)
                self.assertIn('code', response.context['form'].errors)

            fourth = self.client.post(f'{self.forgot_url}?token={self.token}', data)
            self.assertRedirects(fourth, self.previewing_url, fetch_redirect_response=False)
            self.assertIsNone(cache.get(PASSWORD_PREVIEW_KEY.format(token=self.token)))

            previewing = self.client.get(self.previewing_url)
            self.assertContains(previewing, expected_error)

            reloaded = self.client.get(self.previewing_url)
            self.assertNotContains(reloaded, expected_error)
