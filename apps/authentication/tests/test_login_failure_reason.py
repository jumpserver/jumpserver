from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.cache.backends.locmem import LocMemCache
from django.db import DatabaseError
from django.test import TestCase, override_settings

from audits.api import UserLoginLogViewSet
from audits.models import UserLoginLog
from audits.serializers import UserLoginLogSerializer
from authentication import errors
from authentication.backends.base import JMSModelBackend
from orgs.utils import tmp_to_root_org
from users.models import User
from users.utils import LoginBlockUtil


@override_settings(
    AUTHENTICATION_BACKENDS=[settings.AUTH_BACKEND_MODEL, settings.AUTH_BACKEND_PUBKEY],
    AUTH_LDAP=False, AUTH_LDAP_HA=False, AUTH_RADIUS=False, AUTH_OPENID=False,
    AUTH_CUSTOM=False, AUTH_TEMP_TOKEN=False,
    ONLY_ALLOW_EXIST_USER_AUTH=False, ONLY_ALLOW_AUTH_FROM_SOURCE=False,
    SECURITY_LOGIN_LIMIT_COUNT=5, SECURITY_LOGIN_LIMIT_TIME=10,
)
class LoginFailureReasonTests(TestCase):
    def setUp(self) -> None:
        User.objects.bulk_create([
            User(username='audit-test', email='audit@example.test', password=make_password('Test-password')),
        ])
        self.enterContext(patch('users.utils.cache', LocMemCache(self.id(), {})))

    def failed_login(self, username: str, path: str = 'auth', **data: str) -> tuple[dict, UserLoginLog]:
        response = self.client.post(
            f'/api/v1/authentication/{path}/', {'username': username, 'password': 'wrong', **data},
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
                self.assertEqual(log.reason_code, errors.reason_invalid_login)
                self.assertEqual(log.reason_params, {'times_try': 4, 'block_time': 10, 'audit_reason': code})
                self.assertEqual(log.reason, public[:128])
                self.assertEqual(log.reason_display, public)
                self.assertNotIn('reason_params', UserLoginLogSerializer(log).data)
                with tmp_to_root_org():
                    audit_log = UserLoginLogViewSet().get_queryset().get(pk=log.pk)
                self.assertEqual(UserLoginLogSerializer(audit_log).data['reason_display'], errors.reason_choices[code])

    @override_settings(SECURITY_LOGIN_LIMIT_COUNT=1)
    def test_lockout_takes_precedence(self) -> None:
        with patch('authentication.notifications.publish_login_blocked'):
            response, log = self.failed_login('audit-test')
        self.assertEqual(response['error'], 'block_login')
        self.assertEqual(log.reason_code, errors.reason_block_user_login)
        self.assertNotIn('audit_reason', log.reason_params)
        self.assertTrue(LoginBlockUtil('audit-test', '127.0.0.1').is_block())

    def test_inactive_account_keeps_its_existing_audit_reason(self) -> None:
        User.objects.filter(username='audit-test').update(is_active=False)
        response, log = self.failed_login('audit-test', password='Test-password')
        self.assertEqual(response['error'], 'password_failed')
        self.assertEqual(log.reason_code, errors.reason_user_inactive)
        self.assertNotIn('audit_reason', log.reason_params)

    def test_service_account_cannot_log_in(self) -> None:
        from authentication.backends.base import JMSBaseAuthBackend
        from authentication.backends.passkey.backends import PasskeyAuthBackend

        sa = User.objects.create(
            username='svc-login-test', name='svc-login-test',
            is_service_account=True, password=make_password('Test-password'),
        )
        self.assertFalse(JMSBaseAuthBackend().user_can_authenticate(sa))
        self.assertFalse(PasskeyAuthBackend().user_can_authenticate(sa))
        self.assertIsNone(JMSModelBackend().get_user(sa.pk))
        self.assertIsNone(PasskeyAuthBackend().get_user(sa.pk))
        response, log = self.failed_login('svc-login-test', password='Test-password')
        self.assertEqual(response['error'], 'password_failed')
        self.assertEqual(log.reason_code, errors.reason_service_account_forbidden)

    @override_settings(ONLY_ALLOW_EXIST_USER_AUTH=True)
    def test_missing_user_rejected_before_authentication(self) -> None:
        response, log = self.failed_login('missing-user')
        self.assertEqual(response['error'], 'password_failed')
        self.assertEqual(log.reason_params['audit_reason'], errors.reason_user_not_exist)

    def test_nonlocal_and_unusable_passwords_are_not_password_mistakes(self) -> None:
        User.objects.bulk_create([
            User(username='empty', password=''),
            User(username='disabled-password', password=make_password(None)),
            User(username='directory', source=User.Source.ldap, password=make_password('test')),
        ])
        for username in ('empty', 'disabled-password', 'directory'):
            with self.subTest(username=username):
                _, log = self.failed_login(username)
                self.assertNotIn('audit_reason', log.reason_params)

    def test_public_key_is_not_a_password_failure(self) -> None:
        _, log = self.failed_login('audit-test', password='', public_key='test-key')
        self.assertNotIn('audit_reason', log.reason_params)

    def test_token_login_uses_the_same_audit_reason(self) -> None:
        _, log = self.failed_login('audit-test', path='tokens')
        self.assertEqual(log.reason_params['audit_reason'], errors.reason_incorrect_password)

    def test_password_verification_is_not_a_login(self) -> None:
        self.client.force_login(User.objects.get(username='audit-test'), backend=settings.AUTH_BACKEND_MODEL)
        _, log = self.failed_login('audit-test', path='password/verify')
        self.assertNotIn('audit_reason', log.reason_params)

    def test_failed_audit_lookup_keeps_the_generic_reason(self) -> None:
        user = User.objects.get(username='audit-test')
        with patch.object(User.objects, 'get_by_natural_key', side_effect=[user, DatabaseError]):
            response, log = self.failed_login('audit-test')
        self.assertEqual(log.reason_display, response['msg'])
        self.assertNotIn('audit_reason', log.reason_params)

    def test_backend_exception_keeps_the_public_error_generic(self) -> None:
        with patch.object(JMSModelBackend, 'authenticate', side_effect=DatabaseError):
            response, log = self.failed_login('audit-test')
        self.assertEqual(log.reason_code, errors.reason_invalid_login)
        self.assertEqual(response, {
            'error': 'password_failed', 'msg': errors.invalid_login_msg.format(times_try=4, block_time=10),
        })

    def test_legacy_and_unknown_audit_reasons_stay_generic(self) -> None:
        _, log = self.failed_login('audit-test')
        with tmp_to_root_org():
            audit_log = UserLoginLogViewSet().get_queryset().get(pk=log.pk)
        audit_log.reason_params.pop('audit_reason')
        self.assertEqual(audit_log.reason_display, log.reason_display)
        audit_log.reason_params['audit_reason'] = errors.reason_user_inactive
        self.assertEqual(audit_log.reason_display, log.reason_display)

    @override_settings(
        AUTH_LDAP=True, AUTHENTICATION_BACKENDS=[settings.AUTH_BACKEND_MODEL, settings.AUTH_BACKEND_LDAP],
    )
    def test_directory_failure_is_ambiguous(self) -> None:
        with patch('authentication.backends.ldap.LDAPAuthorizationBackend.authenticate', return_value=None) as ldap:
            _, log = self.failed_login('missing-user')
        ldap.assert_called_once()
        self.assertNotIn('audit_reason', log.reason_params)
