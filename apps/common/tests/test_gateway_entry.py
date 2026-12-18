import importlib
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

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
