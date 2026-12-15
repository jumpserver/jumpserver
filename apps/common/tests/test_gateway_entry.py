import importlib
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from common.urls import api_urls
from settings.serializers.public import PrivateSettingSerializer, PublicSettingSerializer


class GatewayEntryTests(SimpleTestCase):
    def test_settings_flag_is_only_available_after_authentication(self) -> None:
        self.assertNotIn('JUMPWAF_SSO_ENABLED', PublicSettingSerializer().fields)
        fields = PrivateSettingSerializer().fields
        self.assertIn('JUMPWAF_SSO_ENABLED', fields)
        self.assertNotIn('JUMPWAF_SSO_ORIGIN', fields)

    def test_community_and_disabled_gateways_do_not_register_an_issuer(self) -> None:
        self.addCleanup(importlib.reload, api_urls)
        for xpack, enabled in ((False, False), (False, True), (True, False)):
            with self.subTest(xpack=xpack, enabled=enabled), override_settings(
                XPACK_ENABLED=xpack, JUMPWAF_SSO_ENABLED=enabled, JDMC_ENABLED=False
            ), patch.dict('sys.modules', {'xpack.plugins.jumpwaf.api': None}):
                urls = importlib.reload(api_urls).urlpatterns
                self.assertFalse(any(item.name == 'jumpwaf-sso' for item in urls))
