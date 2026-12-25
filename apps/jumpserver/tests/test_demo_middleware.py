from unittest.mock import patch

from django.core.exceptions import MiddlewareNotUsed
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase

from jumpserver.middleware import DemoMiddleware


class DemoMiddlewareTests(SimpleTestCase):
    def setUp(self) -> None:
        self.get_response = lambda request: HttpResponse('downstream')
        self.factory = RequestFactory()

    def request(self, method: str, path: str):
        return getattr(self.factory, method.lower())(path)

    def test_enabled_middleware_blocks_unsafe_request(self) -> None:
        with patch.object(DemoMiddleware, 'DEMO_MODE_ENABLED', True):
            middleware = DemoMiddleware(self.get_response)

            response = middleware(self.request('POST', '/demo-probe/'))
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.content.decode(), 'Demo mode, only safe request accepted')

            response = middleware(self.request('GET', '/demo-probe/'))
            self.assertEqual(response.status_code, 200)

            response = middleware(self.request('HEAD', '/demo-probe/'))
            self.assertEqual(response.status_code, 200)

    def test_enabled_middleware_allows_current_login_and_connect_routes(self) -> None:
        allowed_posts = (
            '/core/auth/login/',
            '/core/auth/login/mfa/',
            '/api/v1/authentication/auth/',
            '/api/v1/authentication/tokens/',
            '/api/v1/authentication/mfa/verify/',
            '/api/v1/authentication/connection-token/',
            '/api/v1/users/connection-token/',
            '/api/v1/users/profile/',
            '/api/v1/terminal/sessions/',
        )
        blocked_posts = (
            '/users/login/',
            '/api/users/v1/auth/login/',
            '/api/terminal/sessions/',
            '/core/auth/logout/',
            '/api/v1/authentication/admin-connection-token/',
            '/api/v1/users/users/',
        )

        with patch.object(DemoMiddleware, 'DEMO_MODE_ENABLED', True):
            middleware = DemoMiddleware(self.get_response)

            for path in allowed_posts:
                with self.subTest(path=path, expected=200):
                    response = middleware(self.request('POST', path))
                    self.assertEqual(response.status_code, 200)

            for path in blocked_posts:
                with self.subTest(path=path, expected=403):
                    response = middleware(self.request('POST', path))
                    self.assertEqual(response.status_code, 403)

    def test_disabled_middleware_is_unloaded(self) -> None:
        with patch.object(DemoMiddleware, 'DEMO_MODE_ENABLED', False):
            with self.assertRaises(MiddlewareNotUsed):
                DemoMiddleware(self.get_response)
