from unittest.mock import patch

from django.core.exceptions import MiddlewareNotUsed
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory, SimpleTestCase

from jumpserver.middleware import DemoMiddleware

SAMPLE_UUID = '00000000-0000-0000-0000-000000000001'


class DemoMiddlewareTests(SimpleTestCase):
    def setUp(self) -> None:
        self.get_response = lambda request: HttpResponse('downstream')
        self.factory = RequestFactory()

    def request(self, method: str, path: str) -> HttpRequest:
        return getattr(self.factory, method.lower())(path)

    def test_enabled_middleware_blocks_unsafe_request(self) -> None:
        with patch.object(DemoMiddleware, 'DEMO_MODE_ENABLED', True):
            middleware = DemoMiddleware(self.get_response)

            response = middleware(self.request('POST', '/demo-probe/'))
            self.assertEqual(response.status_code, 403)
            assert isinstance(response, HttpResponse)
            self.assertEqual(response.content.decode(), 'Demo mode, only safe request accepted')

            response = middleware(self.request('GET', '/demo-probe/'))
            self.assertEqual(response.status_code, 200)

            response = middleware(self.request('HEAD', '/demo-probe/'))
            self.assertEqual(response.status_code, 200)

    def test_enabled_middleware_allows_current_login_and_connect_routes(self) -> None:
        allowed_requests = (
            ('POST', '/core/auth/login/'),
            ('POST', '/core/auth/login/mfa/'),
            ('POST', '/core/auth/login/mfa/radius-push/'),
            ('POST', '/core/auth/login/mfa/face/capture/'),
            ('POST', '/core/auth/login/wait-confirm/'),
            ('POST', '/api/v1/authentication/auth/'),
            ('POST', '/api/v1/authentication/tokens/'),
            ('POST', '/api/v1/authentication/mfa/verify/'),
            ('POST', '/api/v1/authentication/mfa/challenge/'),
            ('POST', '/api/v1/authentication/mfa/select/'),
            ('POST', '/api/v1/authentication/mfa/send-code/'),
            ('POST', '/api/v1/authentication/passkeys/auth/'),
            ('POST', '/api/v1/authentication/connection-token/'),
            ('POST', '/api/v1/authentication/connection-token/exchange/'),
            ('POST', '/api/v1/authentication/connection-token/acl/batch/'),
            ('POST', f'/api/v1/authentication/connection-token/{SAMPLE_UUID}/rdp-file/'),
            ('POST', f'/api/v1/authentication/connection-token/{SAMPLE_UUID}/client-url/'),
            ('POST', f'/api/v1/authentication/connection-token/{SAMPLE_UUID}/svnc-file/'),
            ('POST', f'/api/v1/authentication/connection-token/{SAMPLE_UUID}/acl/'),
            ('POST', '/api/v1/users/connection-token/'),
            ('POST', '/api/v1/users/connection-token/exchange/'),
            ('POST', '/api/v1/authentication/super-connection-token/'),
            ('POST', '/api/v1/authentication/super-connection-token/secret/'),
            ('POST', '/api/v1/authentication/super-connection-token/applet-option/'),
            ('POST', '/api/v1/authentication/super-connection-token/virtual-app-option/'),
            ('POST', '/api/v1/authentication/super-connection-token/applet-account/release/'),
            ('POST', f'/api/v1/authentication/super-connection-token/{SAMPLE_UUID}/acl/'),
            ('PATCH', '/api/v1/authentication/super-connection-token/renewal/'),
            ('POST', '/api/v1/authentication/face/callback/'),
            ('POST', '/api/v1/authentication/face/context/'),
            ('POST', '/api/v1/authentication/face-monitor/callback/'),
            ('POST', '/api/v1/authentication/face-monitor/context/'),
            ('GET', '/api/v1/users/profile/'),
            ('GET', '/api/v1/users/profile/permissions/'),
            ('POST', '/api/v1/terminal/sessions/'),
            ('PATCH', f'/api/v1/terminal/sessions/{SAMPLE_UUID}/'),
            ('POST', f'/api/v1/terminal/sessions/{SAMPLE_UUID}/replay/'),
            ('POST', f'/api/v1/terminal/sessions/{SAMPLE_UUID}/lifecycle_log/'),
            ('POST', '/api/v1/terminal/sessions/join/validate/'),
            ('POST', '/api/v1/terminal/commands/'),
            ('POST', '/api/v1/terminal/commands/insecure-command/'),
            ('POST', '/api/v1/terminal/status/'),
            ('POST', f'/api/v1/terminal/terminals/{SAMPLE_UUID}/status/'),
            ('POST', '/api/v1/terminal/session-sharings/'),
            ('POST', '/api/v1/terminal/session-join-records/'),
            ('PATCH', f'/api/v1/terminal/session-join-records/{SAMPLE_UUID}/finished/'),
            ('PATCH', f'/api/v1/terminal/tasks/{SAMPLE_UUID}/'),
            ('POST', '/api/v1/audits/ftp-logs/'),
            ('POST', f'/api/v1/audits/ftp-logs/{SAMPLE_UUID}/upload/'),
            ('PATCH', f'/api/v1/audits/ftp-logs/{SAMPLE_UUID}/'),
            ('POST', '/api/v1/acls/login-asset/check/'),
            ('POST', '/api/v1/acls/command-filter-acls/command-review/'),
            ('POST', '/api/v1/tickets/ticket-session-relation/'),
        )
        blocked_requests = (
            # Legacy routes
            ('POST', '/users/login/'),
            ('POST', '/api/users/v1/auth/login/'),
            ('POST', '/api/terminal/sessions/'),
            # Non-login auth routes and disallowed methods on allowed routes
            ('POST', '/core/auth/logout/'),
            ('PUT', '/core/auth/login/'),
            ('DELETE', '/api/v1/authentication/tokens/'),
            ('POST', '/api/v1/authentication/admin-connection-token/'),
            ('POST', '/api/v1/authentication/passkeys/register/'),
            ('PATCH', f'/api/v1/authentication/connection-token/{SAMPLE_UUID}/'),
            ('PATCH', f'/api/v1/authentication/connection-token/{SAMPLE_UUID}/expire/'),
            ('PATCH', f'/api/v1/authentication/connection-token/{SAMPLE_UUID}/reuse/'),
            ('DELETE', f'/api/v1/authentication/connection-token/{SAMPLE_UUID}/'),
            ('POST', '/api/v1/users/users/'),
            # User profile management operations
            ('POST', '/api/v1/users/profile/'),
            ('PUT', '/api/v1/users/profile/'),
            ('PATCH', '/api/v1/users/profile/'),
            ('PUT', '/api/v1/users/profile/password/'),
            ('POST', '/api/v1/users/profile/mfa/reset/'),
            ('PATCH', '/api/v1/users/profile/lock-password/'),
            ('PATCH', '/api/v1/users/profile/file-encryption/'),
            ('PATCH', '/api/v1/users/profile/idle-lock/'),
            ('PATCH', '/api/v1/users/preference/'),
            # Terminal storage, component, and session management operations
            ('POST', '/api/v1/terminal/replay-storages/'),
            ('PUT', f'/api/v1/terminal/replay-storages/{SAMPLE_UUID}/'),
            ('PATCH', f'/api/v1/terminal/replay-storages/{SAMPLE_UUID}/'),
            ('DELETE', f'/api/v1/terminal/replay-storages/{SAMPLE_UUID}/'),
            ('POST', '/api/v1/terminal/command-storages/'),
            ('PUT', f'/api/v1/terminal/command-storages/{SAMPLE_UUID}/'),
            ('PATCH', f'/api/v1/terminal/command-storages/{SAMPLE_UUID}/'),
            ('DELETE', f'/api/v1/terminal/command-storages/{SAMPLE_UUID}/'),
            ('POST', '/api/v1/terminal/terminals/'),
            ('PATCH', f'/api/v1/terminal/terminals/{SAMPLE_UUID}/'),
            ('DELETE', f'/api/v1/terminal/terminals/{SAMPLE_UUID}/'),
            ('POST', '/api/v1/terminal/terminal-registrations/'),
            ('POST', '/api/v1/terminal/endpoints/'),
            ('PATCH', f'/api/v1/terminal/endpoint-rules/{SAMPLE_UUID}/'),
            ('POST', '/api/v1/terminal/tasks/kill-session/'),
            ('POST', '/api/v1/terminal/applets/'),
            ('DELETE', f'/api/v1/terminal/sessions/{SAMPLE_UUID}/'),
            ('PUT', f'/api/v1/terminal/sessions/{SAMPLE_UUID}/'),
            ('DELETE', f'/api/v1/terminal/commands/{SAMPLE_UUID}/'),
        )

        with patch.object(DemoMiddleware, 'DEMO_MODE_ENABLED', True):
            middleware = DemoMiddleware(self.get_response)

            for method, path in allowed_requests:
                with self.subTest(method=method, path=path, expected=200):
                    response = middleware(self.request(method, path))
                    self.assertEqual(response.status_code, 200)

            for method, path in blocked_requests:
                with self.subTest(method=method, path=path, expected=403):
                    response = middleware(self.request(method, path))
                    self.assertEqual(response.status_code, 403)

    def test_disabled_middleware_is_unloaded(self) -> None:
        with patch.object(DemoMiddleware, 'DEMO_MODE_ENABLED', False):
            with self.assertRaises(MiddlewareNotUsed):
                DemoMiddleware(self.get_response)
