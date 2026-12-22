import importlib
import socket
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from common.gateway import gateway_issuer_available, require_gateway_issuer
from common.urls import api_urls
from settings.serializers.public import PrivateSettingSerializer, PublicSettingSerializer


class GatewayEntryTests(SimpleTestCase):
    def test_settings_flag_is_only_available_after_authentication(self) -> None:
        self.assertNotIn('JUMPWAF_SSO_ENABLED', PublicSettingSerializer().fields)
        self.assertNotIn('JUMPGATE_SSO_ENABLED', PublicSettingSerializer().fields)
        fields = PrivateSettingSerializer().fields
        self.assertIn('JUMPGATE_SSO_ENABLED', fields)
        self.assertIn('JUMPWAF_SSO_ENABLED', fields)
        self.assertNotIn('JUMPGATE_SSO_ORIGIN', fields)

    def test_community_and_disabled_gateways_do_not_register_an_issuer(self) -> None:
        self.addCleanup(importlib.reload, api_urls)
        for xpack, enabled in ((False, False), (False, True), (True, False)):
            with self.subTest(xpack=xpack, enabled=enabled), override_settings(
                XPACK_ENABLED=xpack, JUMPGATE_SSO_ENABLED=enabled, JDMC_ENABLED=False
            ), patch.dict('sys.modules', {'xpack.plugins.jumpgate.api': None}):
                urls = importlib.reload(api_urls).urlpatterns
                self.assertFalse(any(item.name in ('jumpgate-sso', 'jumpwaf-sso') for item in urls))

    def test_both_names_enforce_the_same_enterprise_view(self) -> None:
        self.addCleanup(importlib.reload, api_urls)
        with override_settings(XPACK_ENABLED=True, JUMPGATE_SSO_ENABLED=True, JDMC_ENABLED=False,
                               JUMPGATE_SSO_ISSUER='test.Issuer'), patch('django.utils.module_loading.import_string') as load:
            from django.views import View
            load.return_value = View
            urls = importlib.reload(api_urls).urlpatterns
            routes = [item for item in urls if item.name in ('jumpgate-sso', 'jumpwaf-sso')]
            self.assertEqual({str(item.pattern) for item in routes}, {'jumpgate/sso/', 'jumpwaf/sso/'})
            self.assertTrue(all(item.callback.view_class is View for item in routes))


@override_settings(XPACK_ENABLED=True, JUMPGATE_SSO_ENABLED=True)
class LiveIssuerTests(SimpleTestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'issue.sock'
        self.enterContext(patch('common.gateway.ISSUER_SOCKET', self.path))

    def test_switch_without_reloading_core_or_sending_a_ticket_request(self) -> None:
        request = RequestFactory().get('/api/v1/common/jumpgate/sso/')

        @require_gateway_issuer
        def issuer(request: HttpRequest) -> HttpResponse:
            return HttpResponse(status=403)

        self.assertEqual(issuer(request).status_code, 404)
        for _ in range(2):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(self.path))
                listener.listen()
                listener.settimeout(1)
                self.assertEqual(issuer(request).status_code, 403)
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(1)
                    self.assertEqual(peer.recv(1), b'')
            # Simulate an unclean Web exit without unlinking the socket first.
            response = issuer(request)
            self.assertEqual(response.status_code, 404)
            self.assertIn('no-store', response['Cache-Control'])
            self.path.unlink()

    def test_disabled_or_unsafe_issuer_does_not_connect(self) -> None:
        self.path.touch()
        with patch('common.gateway.socket.socket') as connect:
            self.assertFalse(gateway_issuer_available())
            self.path.unlink()
            self.path.symlink_to(self.path.parent / 'missing')
            self.assertFalse(gateway_issuer_available())
            with override_settings(XPACK_ENABLED=False):
                self.assertFalse(gateway_issuer_available())
            with override_settings(JUMPGATE_SSO_ENABLED=False):
                self.assertFalse(gateway_issuer_available())
            connect.assert_not_called()
