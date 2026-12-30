from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.cache.backends.locmem import LocMemCache
from django.db import DatabaseError
from django.test import TestCase, override_settings

from audits.models import UserLoginLog
from audits.serializers import MyLoginLogSerializer, UserLoginLogSerializer
from authentication import errors
from authentication.backends.base import JMSModelBackend
from users.models import User
from users.utils import LoginBlockUtil


@override_settings(
    AUTHENTICATION_BACKENDS=[settings.AUTH_BACKEND_MODEL, settings.AUTH_BACKEND_PUBKEY],
    ONLY_ALLOW_EXIST_USER_AUTH=False, ONLY_ALLOW_AUTH_FROM_SOURCE=False,
    SECURITY_LOGIN_LIMIT_COUNT=5, SECURITY_LOGIN_LIMIT_TIME=10,
)
class LoginFailureReasonTests(TestCase):
    def setUp(self) -> None:
        User.objects.bulk_create([
            User(username='audit-test', email='audit@example.test', password=make_password('Test-password')),
        ])
        self.enterContext(patch('users.utils.cache', LocMemCache(self.id(), {})))

    def failed_login(self, username: str, **data: str) -> tuple[dict, UserLoginLog]:
        response = self.client.post(
            '/api/v1/authentication/auth/', {'username': username, 'password': 'wrong', **data},
            content_type='application/json',
        )
        self.assertEqual(LoginBlockUtil(username, '127.0.0.1').get_failed_count(), 1)
        self.assertEqual(response.status_code, 400)
        return response.json(), UserLoginLog.objects.get(username=username)

    def test_only_auditors_can_distinguish_local_password_failures(self) -> None:
        for username, code in (
            ('audit-test', errors.reason_incorrect_password),
            ('audit@example.test', errors.reason_incorrect_password),
            ('missing-user', errors.reason_user_not_exist),
        ):
            with self.subTest(username=username):
                response, log = self.failed_login(username)
                public = errors.invalid_login_msg.format(times_try=4, block_time=10)
                self.assertEqual(response, {'error': 'password_failed', 'msg': public})
                self.assertEqual(log.reason_code, code)
                self.assertEqual(UserLoginLogSerializer(log).data['reason_display'], errors.reason_choices[code])
                personal = MyLoginLogSerializer(log).data
                self.assertEqual(personal['reason'], public)
                self.assertEqual(personal['reason_display'], public)

    @override_settings(SECURITY_LOGIN_LIMIT_COUNT=1)
    def test_lockout_takes_precedence(self) -> None:
        with patch('authentication.notifications.publish_login_blocked'):
            response, log = self.failed_login('audit-test')
        self.assertEqual(response['error'], 'block_login')
        self.assertEqual(log.reason_code, errors.reason_block_user_login)
        self.assertTrue(LoginBlockUtil('audit-test', '127.0.0.1').is_block())

    def test_inactive_account_keeps_its_existing_audit_reason(self) -> None:
        User.objects.filter(username='audit-test').update(is_active=False)
        response, log = self.failed_login('audit-test', password='Test-password')
        self.assertEqual(response['error'], 'password_failed')
        self.assertEqual(log.reason_code, errors.reason_user_inactive)

    @override_settings(ONLY_ALLOW_EXIST_USER_AUTH=True)
    def test_missing_user_rejected_before_authentication(self) -> None:
        response, log = self.failed_login('missing-user')
        self.assertEqual(response['error'], 'password_failed')
        self.assertEqual(log.reason_code, errors.reason_user_not_exist)

    def test_nonlocal_and_unusable_passwords_are_not_password_mistakes(self) -> None:
        User.objects.bulk_create([
            User(username='empty', password=''),
            User(username='disabled-password', password=make_password(None)),
            User(username='directory', source=User.Source.ldap, password=make_password('test')),
        ])
        for username in ('empty', 'disabled-password', 'directory'):
            with self.subTest(username=username):
                _, log = self.failed_login(username)
                self.assertEqual(log.reason_code, errors.reason_invalid_login)

    def test_public_key_is_not_a_password_failure(self) -> None:
        _, log = self.failed_login('audit-test', password='', public_key='test-key')
        self.assertEqual(log.reason_code, errors.reason_invalid_login)

    def test_backend_exception_does_not_imply_an_incorrect_password(self) -> None:
        with patch.object(JMSModelBackend, 'authenticate', side_effect=DatabaseError):
            _, log = self.failed_login('audit-test')
        self.assertEqual(log.reason_code, errors.reason_invalid_login)

    def test_personal_log_with_missing_params_stays_generic(self) -> None:
        log = UserLoginLog(reason_code=errors.reason_incorrect_password, reason='Incorrect password')
        data = MyLoginLogSerializer(log).data
        self.assertEqual(data['reason_display'], errors.reason_choices[errors.reason_password_failed])
        self.assertEqual(data['reason'], data['reason_display'])

    @override_settings(
        AUTH_LDAP=True, AUTHENTICATION_BACKENDS=[settings.AUTH_BACKEND_MODEL, settings.AUTH_BACKEND_LDAP],
    )
    def test_directory_failure_is_ambiguous(self) -> None:
        with patch('authentication.backends.ldap.LDAPAuthorizationBackend.authenticate', return_value=None) as ldap:
            _, log = self.failed_login('missing-user')
        ldap.assert_called_once()
        self.assertEqual(log.reason_code, errors.reason_invalid_login)
