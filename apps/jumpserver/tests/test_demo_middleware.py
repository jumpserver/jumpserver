from unittest.mock import patch

from django.core.exceptions import MiddlewareNotUsed
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase

from jumpserver.middleware import DemoMiddleware


class DemoMiddlewareTests(SimpleTestCase):
    def setUp(self) -> None:
        self.get_response = lambda request: HttpResponse('downstream')

    def test_enabled_middleware_blocks_unsafe_request(self) -> None:
        with patch.object(DemoMiddleware, 'DEMO_MODE_ENABLED', True):
            middleware = DemoMiddleware(self.get_response)

            response = middleware(RequestFactory().post('/demo-probe/'))
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.content.decode(), 'Demo mode, only safe request accepted')

            response = middleware(RequestFactory().get('/demo-probe/'))
            self.assertEqual(response.status_code, 200)

            response = middleware(RequestFactory().post('/api/users/v1/auth/login/'))
            self.assertEqual(response.status_code, 200)

    def test_disabled_middleware_is_unloaded(self) -> None:
        with patch.object(DemoMiddleware, 'DEMO_MODE_ENABLED', False):
            with self.assertRaises(MiddlewareNotUsed):
                DemoMiddleware(self.get_response)
