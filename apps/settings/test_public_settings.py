from datetime import date
from types import ModuleType
from unittest.mock import patch

from django.conf import settings
from django.test import RequestFactory, SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from jumpserver.context_processor import jumpserver_processor
from jumpserver.settings import _xpack
from settings.api.public import OpenPublicSettingApi, PublicSettingApi
from users.models import User


@override_settings(
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class PublicSettingsCopyrightTests(SimpleTestCase):
    def setUp(self) -> None:
        self.api_factory = APIRequestFactory()
        self.request_factory = RequestFactory()
        self.user = User(username='tester', email='tester@example.com', is_active=True)
        setattr(self.user, 'is_org_admin', False)

    def test_default_xpack_license_info_setting_is_empty(self) -> None:
        self.assertEqual(_xpack.XPACK_LICENSE_INFO, {})

    @override_settings(XPACK_ENABLED=False)
    def test_open_public_setting_returns_dynamic_copyright_in_interface(self) -> None:
        with patch('jumpserver.context_processor.timezone.localdate', return_value=date(2026, 12, 31)):
            response_2026 = OpenPublicSettingApi.as_view()(
                self.api_factory.get('/api/v1/settings/public/open/')
            )
        self.assertEqual(response_2026.status_code, 200)
        self.assertEqual(response_2026.data['INTERFACE']['copyright'], '© 2014-2026 FIT2CLOUD 飞致云')
        self.assertNotIn('XPACK_LICENSE_INFO', response_2026.data)

        with patch('jumpserver.context_processor.timezone.localdate', return_value=date(2027, 1, 1)):
            response_2027 = OpenPublicSettingApi.as_view()(
                self.api_factory.get('/api/v1/settings/public/open/')
            )
        self.assertEqual(response_2027.status_code, 200)
        self.assertEqual(response_2027.data['INTERFACE']['copyright'], '© 2014-2027 FIT2CLOUD 飞致云')

    @override_settings(XPACK_ENABLED=False, XPACK_LICENSE_INFO={})
    def test_public_setting_falls_back_corporation_without_mutating_settings(self) -> None:
        request = self.api_factory.get('/api/v1/settings/public/')
        force_authenticate(request, user=self.user)
        with patch('jumpserver.context_processor.timezone.localdate', return_value=date(2027, 1, 1)):
            response = PublicSettingApi.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['INTERFACE']['copyright'], '© 2014-2027 FIT2CLOUD 飞致云')
        self.assertEqual(
            response.data['XPACK_LICENSE_INFO']['corporation'],
            '© 2014-2027 FIT2CLOUD 飞致云',
        )
        self.assertEqual(settings.XPACK_LICENSE_INFO, {})

    @override_settings(XPACK_ENABLED=False, XPACK_LICENSE_INFO={'corporation': 'Acme Corp'})
    def test_public_setting_preserves_existing_license_corporation(self) -> None:
        request = self.api_factory.get('/api/v1/settings/public/')
        force_authenticate(request, user=self.user)
        with patch('jumpserver.context_processor.timezone.localdate', return_value=date(2027, 1, 1)):
            response = PublicSettingApi.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['INTERFACE']['copyright'], '© 2014-2027 FIT2CLOUD 飞致云')
        self.assertEqual(response.data['XPACK_LICENSE_INFO']['corporation'], 'Acme Corp')

    @override_settings(XPACK_ENABLED=True, XPACK_LICENSE_INFO={})
    def test_xpack_enabled_omits_default_copyright_unless_overridden(self) -> None:
        class FakeInterface:
            @staticmethod
            def get_interface_setting(default: dict[str, object]) -> dict[str, object]:
                return dict(default)

        xpack_pkg = ModuleType('xpack')
        plugins_pkg = ModuleType('xpack.plugins')
        interface_pkg = ModuleType('xpack.plugins.interface')
        models_mod = ModuleType('xpack.plugins.interface.models')
        setattr(models_mod, 'Interface', FakeInterface)

        fake_modules = {
            'xpack': xpack_pkg,
            'xpack.plugins': plugins_pkg,
            'xpack.plugins.interface': interface_pkg,
            'xpack.plugins.interface.models': models_mod,
        }
        request = self.api_factory.get('/api/v1/settings/public/')
        force_authenticate(request, user=self.user)
        with patch.dict('sys.modules', fake_modules):
            open_response = OpenPublicSettingApi.as_view()(
                self.api_factory.get('/api/v1/settings/public/open/')
            )
            private_response = PublicSettingApi.as_view()(request)

        self.assertEqual(open_response.status_code, 200)
        self.assertEqual(open_response.data['INTERFACE']['copyright'], '')
        self.assertEqual(private_response.status_code, 200)
        self.assertEqual(private_response.data['INTERFACE']['copyright'], '')
        self.assertEqual(private_response.data['XPACK_LICENSE_INFO'], {})

    @override_settings(XPACK_ENABLED=True, XPACK_LICENSE_INFO={'corporation': 'Acme Corp'})
    def test_xpack_enabled_preserves_custom_interface_copyright_and_license(self) -> None:
        class FakeInterface:
            @staticmethod
            def get_interface_setting(default: dict[str, object]) -> dict[str, object]:
                return {**default, 'copyright': 'Acme © 2027'}

        xpack_pkg = ModuleType('xpack')
        plugins_pkg = ModuleType('xpack.plugins')
        interface_pkg = ModuleType('xpack.plugins.interface')
        models_mod = ModuleType('xpack.plugins.interface.models')
        setattr(models_mod, 'Interface', FakeInterface)

        fake_modules = {
            'xpack': xpack_pkg,
            'xpack.plugins': plugins_pkg,
            'xpack.plugins.interface': interface_pkg,
            'xpack.plugins.interface.models': models_mod,
        }
        request = self.api_factory.get('/api/v1/settings/public/')
        force_authenticate(request, user=self.user)
        with patch.dict('sys.modules', fake_modules):
            open_response = OpenPublicSettingApi.as_view()(
                self.api_factory.get('/api/v1/settings/public/open/')
            )
            private_response = PublicSettingApi.as_view()(request)

        self.assertEqual(open_response.status_code, 200)
        self.assertEqual(open_response.data['INTERFACE']['copyright'], 'Acme © 2027')
        self.assertEqual(private_response.status_code, 200)
        self.assertEqual(private_response.data['INTERFACE']['copyright'], 'Acme © 2027')
        self.assertEqual(private_response.data['XPACK_LICENSE_INFO']['corporation'], 'Acme Corp')

    @override_settings(XPACK_ENABLED=False)
    def test_jumpserver_processor_uses_dynamic_copyright(self) -> None:
        request = self.request_factory.get('/core/auth/login/')
        with patch('jumpserver.context_processor.timezone.localdate', return_value=date(2026, 12, 31)):
            context_2026 = jumpserver_processor(request)
        self.assertEqual(context_2026['COPYRIGHT'], '© 2014-2026 FIT2CLOUD 飞致云')
        self.assertEqual(context_2026['INTERFACE']['copyright'], '© 2014-2026 FIT2CLOUD 飞致云')

        with patch('jumpserver.context_processor.timezone.localdate', return_value=date(2027, 1, 1)):
            context_2027 = jumpserver_processor(request)
        self.assertEqual(context_2027['COPYRIGHT'], '© 2014-2027 FIT2CLOUD 飞致云')
        self.assertEqual(context_2027['INTERFACE']['copyright'], '© 2014-2027 FIT2CLOUD 飞致云')

    @override_settings(XPACK_ENABLED=True)
    def test_jumpserver_processor_clears_default_copyright_when_xpack_enabled(self) -> None:
        request = self.request_factory.get('/core/auth/login/')
        context = jumpserver_processor(request)
        self.assertEqual(context['COPYRIGHT'], '')
        self.assertEqual(context['INTERFACE']['copyright'], '')
