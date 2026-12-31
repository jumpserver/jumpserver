from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.http.response import HttpResponseBase
from django.test import TestCase, override_settings
from django.urls import reverse

from acls.models import LoginACL
from audits.models import UserLoginLog, UserSession
from orgs.utils import tmp_to_root_org
from users.models import User


@override_settings(
    AUTH_WECOM=True,
    WECOM_CORPID='corp-id',
    WECOM_SECRET='corp-secret',
    WECOM_AGENTID='1000001',
    SECURITY_MFA_AUTH_ENABLED_FOR_THIRD_PARTY=False,
)
class ThirdPartyLoginGuardAuditTests(TestCase):
    def setUp(self) -> None:
        scope = tmp_to_root_org()
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)

        self.user = User.objects.create(
            username='wecom-login-user',
            name='WeCom User',
            email='wecom-login-user@example.com',
            wecom_id='wecom-uid-001',
            is_first_login=False,
        )
        self.reviewer = User.objects.create(
            username='wecom-login-reviewer',
            name='WeCom Reviewer',
            email='wecom-login-reviewer@example.com',
            is_first_login=False,
        )
        self.guard_url = reverse('authentication:login-guard')
        UserLoginLog.objects.all().delete()
        UserSession.objects.all().delete()

    def _start_wecom_login(self, login_url_name: str, callback_url_name: str) -> str:
        response = self.client.get(reverse(login_url_name))
        self.assertEqual(response.status_code, 302)
        state = parse_qs(urlsplit(response['Location']).query)['state'][0]
        callback_url = reverse(callback_url_name)
        return f'{callback_url}?code=mock-code&state={state}'

    def _complete_wecom_callback_to_guard(self, login_url_name: str, callback_url_name: str) -> None:
        callback_url = self._start_wecom_login(login_url_name, callback_url_name)
        mock_wecom = MagicMock()
        mock_wecom.get_user_id_by_code.return_value = (self.user.wecom_id, None)
        with (
            patch('common.sdk.im.wecom.WeCom', return_value=mock_wecom),
            patch('authentication.views.wecom.WeCom', return_value=mock_wecom),
        ):
            callback_response = self.client.get(callback_url)
        self.assertEqual(callback_response.status_code, 302)
        self.assertEqual(urlsplit(callback_response['Location']).path, self.guard_url)

    def _call_direct_oauth2_callback(self, state: str) -> HttpResponseBase:
        session = self.client.session
        session['oauth2_state'] = state
        session.save()

        setattr(self.user, 'backend', settings.AUTH_BACKEND_OAUTH2)
        callback_url = reverse('authentication:oauth2:login-callback')
        with patch('authentication.backends.oauth2.views.authenticate', return_value=self.user):
            return self.client.get(callback_url, {'code': 'oauth2-code', 'state': state})

    def test_wecom_qr_login_writes_single_login_log_across_guard_and_next_request(self) -> None:
        with patch('audits.signal_handlers.login_log.check_different_city_login_if_need') as check_city:
            self._complete_wecom_callback_to_guard(
                'authentication:wecom-qr-login',
                'authentication:wecom-qr-login-callback',
            )

            guard_response = self.client.get(self.guard_url)
            self.assertEqual(guard_response.status_code, 302)
            self.assertEqual(UserLoginLog.objects.count(), 1)
            self.assertEqual(UserSession.objects.count(), 1)
            self.assertEqual(check_city.call_count, 1)
            self.assertIsNone(self.client.session.get('auth_third_party_required'))
            self.assertEqual(self.client.session.get('auth_third_party_done'), 1)

            next_response = self.client.get('/')
            self.assertIn(next_response.status_code, (200, 302))
            self.assertEqual(UserLoginLog.objects.count(), 1)
            self.assertEqual(UserSession.objects.count(), 1)
            self.assertEqual(check_city.call_count, 1)

    def test_wecom_oauth_login_writes_single_login_log_across_guard_and_next_request(self) -> None:
        with patch('audits.signal_handlers.login_log.check_different_city_login_if_need') as check_city:
            self._complete_wecom_callback_to_guard(
                'authentication:wecom-oauth-login',
                'authentication:wecom-oauth-login-callback',
            )

            guard_response = self.client.get(self.guard_url)
            self.assertEqual(guard_response.status_code, 302)
            self.assertEqual(UserLoginLog.objects.count(), 1)
            self.assertEqual(UserSession.objects.count(), 1)
            self.assertEqual(check_city.call_count, 1)
            self.assertIsNone(self.client.session.get('auth_third_party_required'))
            self.assertEqual(self.client.session.get('auth_third_party_done'), 1)

            self.client.get('/')
            self.assertEqual(UserLoginLog.objects.count(), 1)
            self.assertEqual(UserSession.objects.count(), 1)
            self.assertEqual(check_city.call_count, 1)

    def test_wecom_qr_login_with_notice_acl_notifies_reviewers_once(self) -> None:
        acl = LoginACL.objects.create(
            name='Notice WeCom login',
            action=LoginACL.ActionChoices.notice,
            users={'type': 'ids', 'ids': [str(self.user.pk)]},
        )
        acl.reviewers.add(self.reviewer)

        with patch('audits.signal_handlers.login_log.UserLoginReminderMsg.publish_async') as publish_async:
            self._complete_wecom_callback_to_guard(
                'authentication:wecom-qr-login',
                'authentication:wecom-qr-login-callback',
            )
            self.client.get(self.guard_url)
            self.client.get('/')

        self.assertEqual(UserLoginLog.objects.count(), 1)
        self.assertEqual(publish_async.call_count, 1)

    def test_wecom_qr_login_with_reviewer_exempt_acl_does_not_repeat_guard_or_log(self) -> None:
        acl = LoginACL.objects.create(
            name='Review WeCom login',
            action=LoginACL.ActionChoices.review,
            users={'type': 'ids', 'ids': [str(self.user.pk)]},
        )
        acl.reviewers.add(self.user)

        self._complete_wecom_callback_to_guard(
            'authentication:wecom-qr-login',
            'authentication:wecom-qr-login-callback',
        )
        guard_response = self.client.get(self.guard_url)
        self.assertEqual(guard_response.status_code, 302)
        self.assertNotEqual(urlsplit(guard_response['Location']).path, self.guard_url)
        self.assertEqual(UserLoginLog.objects.count(), 1)

        next_response = self.client.get('/')
        self.assertNotEqual(urlsplit(next_response.get('Location', '')).path, self.guard_url)
        self.assertEqual(UserLoginLog.objects.count(), 1)

    def test_direct_oauth2_callback_still_runs_middleware_acl_and_logs_once(self) -> None:
        callback_response = self._call_direct_oauth2_callback('oauth2-test-state')

        self.assertEqual(callback_response.status_code, 302)
        self.assertEqual(UserLoginLog.objects.count(), 1)
        self.assertIsNone(self.client.session.get('auth_third_party_required'))
        self.assertEqual(self.client.session.get('auth_third_party_done'), 1)

        self.client.get('/')
        self.assertEqual(UserLoginLog.objects.count(), 1)

    def test_direct_oauth2_callback_with_reject_acl_still_blocks_login(self) -> None:
        LoginACL.objects.create(
            name='Reject OAuth2 login',
            action=LoginACL.ActionChoices.reject,
            users={'type': 'ids', 'ids': [str(self.user.pk)]},
        )
        callback_response = self._call_direct_oauth2_callback('oauth2-reject-state')

        self.assertEqual(callback_response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(UserLoginLog.objects.filter(status=True).count(), 0)
        self.assertGreaterEqual(UserLoginLog.objects.filter(status=False).count(), 1)

    def test_direct_oauth2_callback_with_reviewer_exempt_acl_logs_once(self) -> None:
        acl = LoginACL.objects.create(
            name='Review OAuth2 login',
            action=LoginACL.ActionChoices.review,
            users={'type': 'ids', 'ids': [str(self.user.pk)]},
        )
        acl.reviewers.add(self.user)
        callback_response = self._call_direct_oauth2_callback('oauth2-review-state')

        self.assertEqual(callback_response.status_code, 302)
        self.assertEqual(urlsplit(callback_response['Location']).path, self.guard_url)
        self.assertEqual(UserLoginLog.objects.count(), 0)

        guard_response = self.client.get(self.guard_url)
        self.assertEqual(guard_response.status_code, 302)
        self.assertEqual(UserLoginLog.objects.count(), 1)
        self.assertIsNone(self.client.session.get('auth_third_party_required'))
        self.assertEqual(self.client.session.get('auth_third_party_done'), 1)

        self.client.get('/')
        self.assertEqual(UserLoginLog.objects.count(), 1)

    @override_settings(SECURITY_MFA_AUTH_ENABLED_FOR_THIRD_PARTY=True)
    def test_wecom_qr_login_with_mfa_writes_single_login_log(self) -> None:
        self.user.mfa_level = 1
        self.user.save(update_fields=['mfa_level'])

        self._complete_wecom_callback_to_guard(
            'authentication:wecom-qr-login',
            'authentication:wecom-qr-login-callback',
        )
        mfa_redirect = self.client.get(self.guard_url)
        self.assertEqual(mfa_redirect.status_code, 302)
        self.assertEqual(urlsplit(mfa_redirect['Location']).path, reverse('authentication:login-mfa'))
        self.assertEqual(UserLoginLog.objects.count(), 0)

        session = self.client.session
        session['auth_mfa'] = 1
        session['auth_mfa_username'] = self.user.username
        session['auth_mfa_required'] = 0
        session.save()

        guard_response = self.client.get(self.guard_url)
        self.assertEqual(guard_response.status_code, 302)
        self.assertEqual(UserLoginLog.objects.count(), 1)
        self.assertIsNone(self.client.session.get('auth_third_party_required'))
        self.assertEqual(self.client.session.get('auth_third_party_done'), 1)

        self.client.get('/')
        self.assertEqual(UserLoginLog.objects.count(), 1)

    @override_settings(SECURITY_MFA_AUTH_ENABLED_FOR_THIRD_PARTY=True)
    def test_direct_oauth2_with_mfa_writes_single_login_log(self) -> None:
        self.user.mfa_level = 1
        self.user.save(update_fields=['mfa_level'])
        callback_response = self._call_direct_oauth2_callback('oauth2-mfa-state')

        self.assertEqual(callback_response.status_code, 302)
        self.assertEqual(UserLoginLog.objects.count(), 0)
        self.assertEqual(self.client.session.get('auth_mfa_required'), 1)
        self.assertEqual(self.client.session.get('auth_third_party_done'), 1)

        session = self.client.session
        session['auth_mfa'] = 1
        session['auth_mfa_username'] = self.user.username
        session['auth_mfa_required'] = 0
        session.save()

        guard_response = self.client.get(self.guard_url)
        self.assertEqual(guard_response.status_code, 302)
        self.assertEqual(UserLoginLog.objects.count(), 1)
        self.assertIsNone(self.client.session.get('auth_third_party_required'))
        self.assertEqual(self.client.session.get('auth_third_party_done'), 1)

        self.client.get('/')
        self.assertEqual(UserLoginLog.objects.count(), 1)

    def test_guard_does_not_clear_unreviewed_pending_third_party_flag(self) -> None:
        self.client.force_login(self.user, backend=settings.AUTH_BACKEND_OAUTH2)
        session = self.client.session
        session['auth_third_party_required'] = 1
        session.pop('auth_third_party_done', None)
        session.pop('auth_confirm_required', None)
        session.save()

        self.client.get(self.guard_url)
        self.assertEqual(self.client.session.get('auth_third_party_required'), 1)
        self.assertIsNone(self.client.session.get('auth_third_party_done'))
