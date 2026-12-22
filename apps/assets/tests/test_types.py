from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch

from django.conf import settings
from django.db import OperationalError
from django.test import SimpleTestCase

from assets.const.host import HostTypes
from assets.const.database import DatabaseTypes
from assets.const.device import DeviceTypes
from assets.const.types import AllTypes
from assets.const.web import WebTypes


class StartupChoicesTests(SimpleTestCase):
    def test_startup_reuses_default_manifests_but_reload_reads_fresh_data(self) -> None:
        from accounts.automations import methods as account
        from assets.automations import methods as asset
        from assets.models import PlatformPackage

        defaults = [{'id': 'asset', 'types': ['linux']}]
        with (
            patch('assets.const.types.apps') as registry,
            patch.object(asset, 'platform_automation_methods', defaults),
            patch.object(account, 'platform_automation_methods', [{'id': 'account'}]),
            patch.object(asset, 'get_platform_automation_methods', return_value=[{'id': 'new'}]) as assets,
            patch.object(account, 'get_platform_automation_methods', return_value=[]) as accounts,
            patch.object(PlatformPackage, 'get_all_automation_methods', return_value=[{'id': 'db'}]) as packages,
        ):
            registry.ready = False
            methods = AllTypes.load_automation_methods(settings.LANGUAGE_CODE)
            self.assertEqual([item['id'] for item in methods], ['asset', 'account', 'db'])
            methods[0]['types'].append('unix')
            self.assertEqual(defaults[0]['types'], ['linux'])
            assets.assert_not_called()
            accounts.assert_not_called()
            packages.assert_called_once_with(lang=settings.LANGUAGE_CODE)

            language = 'en' if settings.LANGUAGE_CODE != 'en' else 'fr'
            AllTypes.load_automation_methods(language)
            assets.assert_called_once_with(asset.BASE_DIR, language)
            accounts.assert_called_once_with(account.BASE_DIR, language)
            registry.ready = True
            refreshed = AllTypes.load_automation_methods(settings.LANGUAGE_CODE)
            self.assertEqual(refreshed, [{'id': 'new'}, {'id': 'db'}])
            self.assertEqual(packages.call_count, 3)

    def test_dynamic_web_types_are_only_reused_until_ready(self) -> None:
        from assets.models import Platform

        with (
            patch('assets.const.web.apps') as registry,
            patch('assets.const.web._startup_web_types', None),
            patch.object(Platform.objects, 'filter') as query,
        ):
            registry.ready = False
            query.return_value.values_list.side_effect = [['initial'], ['added'], []]
            self.assertIn('initial', dict(WebTypes.get_choices()))
            self.assertIn('initial', dict(WebTypes.get_choices()))
            query.assert_called_once_with(category='web')
            registry.ready = True
            self.assertIn('added', dict(WebTypes.get_choices()))
            self.assertNotIn('added', dict(WebTypes.get_choices()))
            self.assertEqual(query.call_count, 3)

    def test_startup_retries_failed_query_and_caches_successful_empty_result(self) -> None:
        from assets.models import Platform

        with (
            patch('assets.const.web.apps') as registry,
            patch('assets.const.web._startup_web_types', None),
            patch.object(Platform.objects, 'filter') as query,
        ):
            registry.ready = False
            query.return_value.values_list.side_effect = [OperationalError(), []]
            for _ in range(3):
                self.assertIn('website', dict(WebTypes.get_choices()))
            self.assertEqual(query.call_count, 2)


class AllTypesAutomationMethodsTestCase(SimpleTestCase):
    def setUp(self):
        AllTypes._automation_methods_by_language = {}

    def tearDown(self):
        AllTypes._automation_methods_by_language = {}
        super().tearDown()

    def test_missing_request_language_reuses_default_cache(self) -> None:
        with (
            patch('assets.const.types.get_current_request') as current_request,
            patch.object(AllTypes, 'load_automation_methods', return_value=[]) as load,
        ):
            current_request.return_value.LANGUAGE_CODE = None
            default = AllTypes.get_automation_methods(settings.LANGUAGE_CODE)
            self.assertIs(AllTypes.get_automation_methods(), default)
            load.assert_called_once_with(settings.LANGUAGE_CODE)

    def test_concurrent_reads_share_one_load_per_language(self) -> None:
        start = Barrier(8, timeout=5)
        loading = Barrier(2, timeout=5)

        def load(language: str) -> list[dict]:
            # Both languages must be able to load at the same time.
            loading.wait()
            return [{'id': language}]

        def read(language: str) -> list[dict]:
            start.wait()
            return AllTypes.get_automation_methods(language)

        with patch.object(AllTypes, 'load_automation_methods', side_effect=load) as loader:
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(read, ['en', 'zh'] * 4))
            self.assertEqual(loader.call_count, 2)
            for index, language in enumerate(('en', 'zh')):
                first = results[index]
                self.assertEqual(first, [{'id': language}])
                self.assertTrue(all(group is first for group in results[index::2]))

    def test_reload_discards_inflight_results_from_previous_cache(self) -> None:
        started = Event()
        finish = Event()

        def load(language: str) -> list[dict]:
            if language == 'en' and not started.is_set():
                started.set()
                self.assertTrue(finish.wait(5))
                return [{'id': 'old'}]
            return [{'id': 'new'}]

        with patch.object(AllTypes, 'load_automation_methods', side_effect=load):
            with ThreadPoolExecutor(max_workers=1) as pool:
                previous = pool.submit(AllTypes.get_automation_methods, 'en')
                try:
                    self.assertTrue(started.wait(5))
                    AllTypes.reload_automation_methods('zh')
                finally:
                    finish.set()
                self.assertEqual(previous.result(), [{'id': 'old'}])
            self.assertEqual(AllTypes.get_automation_methods('en'), [{'id': 'new'}])

    def test_failed_load_retries_and_empty_result_is_cached(self) -> None:
        with patch.object(AllTypes, 'load_automation_methods', side_effect=[
            ValueError('bad manifest'), [], [{'id': 'updated'}],
        ]) as loader:
            with self.assertRaisesMessage(ValueError, 'bad manifest'):
                AllTypes.get_automation_methods('en')
            self.assertEqual(AllTypes.get_automation_methods('en'), [])
            self.assertEqual(AllTypes.get_automation_methods('en'), [])
            self.assertEqual(loader.call_count, 2)
            self.assertEqual(AllTypes.get_automation_methods('en', reload=True), [{'id': 'updated'}])

    @patch('assets.models.PlatformPackage.get_all_automation_methods')
    @patch('accounts.automations.methods.get_platform_automation_methods')
    @patch('assets.automations.methods.get_platform_automation_methods')
    def test_get_automation_methods_cached_by_language(
        self,
        asset_loader,
        account_loader,
        persisted_loader,
    ):
        asset_loader.return_value = [{'id': 'asset'}]
        account_loader.return_value = [{'id': 'account'}]
        persisted_loader.return_value = [{'id': 'persisted'}]

        first = AllTypes.get_automation_methods(language='en')
        second = AllTypes.get_automation_methods(language='en')

        self.assertEqual(first, second)
        self.assertEqual(
            first,
            [{'id': 'asset'}, {'id': 'account'}, {'id': 'persisted'}]
        )
        self.assertEqual(asset_loader.call_count, 1)
        self.assertEqual(account_loader.call_count, 1)
        self.assertEqual(persisted_loader.call_count, 1)
        self.assertEqual(asset_loader.call_args[0][1], 'en')
        self.assertEqual(account_loader.call_args[0][1], 'en')
        self.assertEqual(persisted_loader.call_args.kwargs['lang'], 'en')

    @patch('assets.models.PlatformPackage.get_all_automation_methods')
    @patch('accounts.automations.methods.get_platform_automation_methods')
    @patch('assets.automations.methods.get_platform_automation_methods')
    def test_reload_automation_methods_refreshes_cache(
        self,
        asset_loader,
        account_loader,
        persisted_loader,
    ):
        asset_loader.side_effect = [[{'id': 'asset-v1'}], [{'id': 'asset-v2'}]]
        account_loader.return_value = []
        persisted_loader.return_value = []

        first = AllTypes.get_automation_methods(language='en')
        second = AllTypes.reload_automation_methods(language='en')

        self.assertEqual(first, [{'id': 'asset-v1'}])
        self.assertEqual(second, [{'id': 'asset-v2'}])
        self.assertEqual(asset_loader.call_count, 2)


class HostTypesInternalPlatformsTestCase(SimpleTestCase):
    def test_virtual_app_host_is_linux_with_required_ssh(self):
        platforms = HostTypes.internal_platforms()[HostTypes.LINUX]
        virtual_app_host = next(
            item for item in platforms if item['name'] == 'VirtualAppHost'
        )

        self.assertEqual(virtual_app_host['_protocols'], ['ssh'])
        self.assertEqual(
            virtual_app_host['protocols_setting']['ssh'],
            {'required': True, 'default': True},
        )
        self.assertEqual(
            virtual_app_host['automation']['ansible_config'],
            {'ansible_connection': 'ssh'},
        )


class DeviceTypesInternalPlatformsTestCase(SimpleTestCase):
    def test_vendor_platforms_use_distinct_types_in_community_edition(self):
        platform_types = DeviceTypes.internal_platforms()
        with self.settings(XPACK_LICENSE_IS_VALID=False):
            choices = dict(DeviceTypes.get_choices())

        for platform_type, name in (('cisco', 'Cisco'), ('huawei', 'Huawei'), ('h3c', 'H3C')):
            with self.subTest(platform_type=platform_type):
                self.assertEqual(platform_types[platform_type], [{'name': name}])
                self.assertIn(platform_type, choices)

        self.assertEqual(platform_types['general'], [{'name': 'General'}])


class OceanBaseTypeTestCase(SimpleTestCase):
    def test_mysql_wire_setting_exposes_modes_only_for_oceanbase(self):
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        from assets.serializers.platform import PlatformProtocolSerializer

        factory = APIRequestFactory()
        for asset_type in ('oceanbase', 'mysql', ''):
            request = Request(factory.get('/', {'name': 'mysql', 'asset_type': asset_type}))
            fields = PlatformProtocolSerializer(context={'request': request}).fields['setting'].serializer.fields
            if asset_type == 'oceanbase':
                self.assertEqual(set(fields['tenant_mode'].choices), {'mysql', 'oracle'})
                self.assertEqual(fields['tenant_mode'].default, 'mysql')
            else:
                self.assertNotIn('tenant_mode', fields)

        for mode in ('oracle', 'mysql', 'invalid'):
            serializer = PlatformProtocolSerializer(data={'name': 'mysql', 'port': 2881, 'setting': {'tenant_mode': mode}})
            self.assertEqual(serializer.is_valid(), mode != 'invalid', serializer.errors)
            if mode != 'invalid':
                self.assertEqual(serializer.validated_data['setting']['tenant_mode'], mode)

    def test_oceanbase_is_enterprise_only_and_uses_mysql_wire(self):
        self.assertNotIn(DatabaseTypes.OCEANBASE, DatabaseTypes.get_community_types())
        self.assertEqual(
            DatabaseTypes._get_protocol_constrains()[DatabaseTypes.OCEANBASE],
            {'choices': ['mysql']},
        )

    def test_internal_platforms_select_tenant_mode_explicitly(self):
        platforms = DatabaseTypes.internal_platforms()[DatabaseTypes.OCEANBASE]
        self.assertEqual([p['name'] for p in platforms], ['OceanBase-MySQL', 'OceanBase-Oracle'])
        self.assertEqual(
            [p['protocols_setting']['mysql']['tenant_mode'] for p in platforms],
            ['mysql', 'oracle'],
        )
