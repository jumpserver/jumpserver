from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from assets.const.web import WEB_ADVANCED_FIELDS
from assets.models import Web, PlatformProtocol
from assets.serializers.asset.info.spec import WebSpecSerializer
from assets.serializers.asset.web import WebSerializer
from assets.serializers.platform import PlatformProtocolSerializer
from authentication.models.connection_token import ConnectionToken
from perms.const import ActionChoices


@override_settings(XPACK_LICENSE_IS_VALID=False)
class WebLicenseTests(SimpleTestCase):
    allowed_urls = ['https://sso.example.com:8443']
    advanced = {
        'script': [{'step': 1, 'command': 'click', 'target': 'id=login'}],
        'success_selector': 'id=done',
        'interactive_selector': 'id=mfa',
    }

    def test_asset_ignores_advanced_fields_without_license(self):
        # Even malformed hidden fields from old clients must not block editing.
        invalid = {field: {'legacy': True} for field in WEB_ADVANCED_FIELDS}
        web = Web(autofill='script', **self.advanced)
        web.interactive_selector = 'legacy selector'
        for autofill in ('no', 'basic'):
            for config in (self.advanced, invalid):
                with self.subTest(autofill=autofill, config=config):
                    serializer = WebSerializer(
                        instance=web, data={'autofill': autofill, **config}, partial=True
                    )
                    self.assertTrue(serializer.is_valid(), serializer.errors)
                    self.assertEqual(serializer.validated_data, {'autofill': autofill})
        self.assertNotIn('script', WebSerializer().fields['autofill'].choices)
        self.assertEqual(web.script, self.advanced['script'])

    def test_asset_accepts_and_clears_allowed_sites_without_license(self):
        web = Web(allowed_urls=self.allowed_urls)
        for sites in (['https://login.example.com:9443'], []):
            with self.subTest(sites=sites):
                serializer = WebSerializer(instance=web, data={'allowed_urls': sites}, partial=True)
                self.assertTrue(serializer.is_valid(), serializer.errors)
                self.assertEqual(serializer.validated_data, {'allowed_urls': sites})
        self.assertEqual(WebSpecSerializer(web).data['allowed_urls'], self.allowed_urls)

    def test_asset_validates_allowed_sites_without_license(self):
        for site in ('*', 'https://sso.example.com/login', 'ftp://sso.example.com'):
            with self.subTest(site=site):
                serializer = WebSerializer(instance=Web(), data={'allowed_urls': [site]}, partial=True)
                self.assertFalse(serializer.is_valid())
                self.assertIn('allowed_urls', serializer.errors)

    def test_ignored_asset_fields_do_not_apply_defaults_on_full_update(self):
        class WebSettingsSerializer(WebSerializer):
            class Meta(WebSerializer.Meta):
                fields = ['autofill', *WEB_ADVANCED_FIELDS]

        serializer = WebSettingsSerializer(instance=Web(**self.advanced), data={'autofill': 'no'})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data, {'autofill': 'no'})

    def test_platform_accepts_advanced_configuration_without_license(self):
        config = {'autofill': 'script', 'allowed_urls': self.allowed_urls, **self.advanced}
        for protocol in ('http', 'https'):
            for instance in (None, PlatformProtocol(name=protocol, setting={})):
                with self.subTest(protocol=protocol, update=instance is not None):
                    serializer = PlatformProtocolSerializer(
                        instance=instance, data={'name': protocol, 'setting': config}, partial=True
                    )
                    self.assertTrue(serializer.is_valid(), serializer.errors)
                    self.assertEqual(serializer.validated_data['setting'], config)
        serializer = PlatformProtocolSerializer(
            data=[{'name': 'http', 'setting': config}], many=True, partial=True
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data[0]['setting'], config)

    def test_platform_setting_choices_follow_license(self):
        for licensed in (False, True, False):
            with self.subTest(licensed=licensed), override_settings(XPACK_LICENSE_IS_VALID=licensed):
                serializer = PlatformProtocolSerializer(context={
                    'request': SimpleNamespace(query_params={'name': 'http'})
                }).get_setting_serializer()
                expected = {'no', 'basic', 'script'} if licensed else {'no', 'basic'}
                self.assertEqual(set(serializer.fields['autofill'].choices), expected)
                for name in ('script', 'success_selector', 'interactive_selector'):
                    self.assertFalse(serializer.fields[name].read_only)

    def test_asset_script_choice_is_rejected_without_license(self):
        serializer = WebSerializer(instance=Web(), data={'autofill': 'script'}, partial=True)
        self.assertFalse(serializer.is_valid())
        self.assertEqual(serializer.errors['autofill'][0].code, 'invalid_choice')

    @override_settings(XPACK_LICENSE_IS_VALID=True)
    def test_licensed_asset_still_validates_and_accepts_advanced_fields(self):
        config = {'autofill': 'script', 'allowed_urls': self.allowed_urls, **self.advanced}
        serializer = WebSerializer(instance=Web(), data=config, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data['allowed_urls'], self.allowed_urls)
        for field in WEB_ADVANCED_FIELDS:
            self.assertEqual(serializer.validated_data[field], self.advanced[field])
        serializer = WebSerializer(
            instance=Web(autofill='script'),
            data={'script': [{'step': 1, 'command': 'legacy-command'}]}, partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('script', serializer.errors)

    @override_settings(XPACK_LICENSE_IS_VALID=True)
    def test_inactive_script_format_is_not_validated(self):
        script = [{'step': 1, 'command': 'legacy-command'}]
        for autofill in ('no', 'basic'):
            with self.subTest(autofill=autofill):
                serializer = WebSerializer(
                    instance=Web(autofill=autofill), data={'script': script}, partial=True
                )
                self.assertTrue(serializer.is_valid(), serializer.errors)
                self.assertEqual(serializer.validated_data['script'], script)

    @patch('authentication.services.connection_acl.validate_connection_policy')
    @patch('acls.models.ConnectMethodACL.is_method_allowed', return_value=True)
    def test_existing_asset_and_platform_configuration_can_connect(self, _allowed, _policy):
        account = SimpleNamespace(
            actions=ActionChoices.connect, date_expired=timezone.now() + timezone.timedelta(days=1),
        )
        for autofill in ('no', 'basic', 'script'):
            for inherited in (False, True):
                for protocol in ('http', 'https'):
                    with self.subTest(autofill=autofill, inherited=inherited, protocol=protocol):
                        config = {'autofill': autofill, 'allowed_urls': self.allowed_urls, **self.advanced}
                        token = SimpleNamespace(
                            acl_ready=True, is_active=True, is_expired=False, user=SimpleNamespace(is_valid=True),
                            asset=SimpleNamespace(org_id=None, is_active=True, spec_info={} if inherited else config),
                            protocol=protocol, connect_method='web', platform=SimpleNamespace(protocols=Mock()),
                            account='user', personal_credential_id=None, date_created=timezone.now(),
                            get_permed_account=Mock(return_value=account),
                            has_account_permission=ConnectionToken.has_account_permission,
                        )
                        token.platform.protocols.filter.return_value.first.return_value = SimpleNamespace(
                            setting=config if inherited else {}
                        )
                        self.assertTrue(ConnectionToken.is_valid(token))
