import sys
from importlib.util import find_spec, module_from_spec
from unittest.mock import Mock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase

from assets.icons import decode_icon_upload
from common.utils.phone import normalize_phone_number
from notifications.backends.slack import Slack
from settings.api.chat import ChatAIProviderMixin
from terminal.utils.loki_client import LokiClient
from tickets.attachments import validate_attachments


class LazyWebImportTests(SimpleTestCase):
    def test_web_modules_import_without_feature_dependencies(self) -> None:
        blocked = (
            'PIL', 'phonenumbers', 'pyzipper', 'websockets.sync.client', 'httpx',
            'common.sdk.im.slack', 'common.utils.ip.geoip',
        )
        modules = (
            'assets.icons', 'tickets.attachments', 'terminal.utils.loki_client',
            'common.const.choices', 'common.serializers.fields', 'common.utils.phone',
            'common.validators', 'common.drf.renders.base', 'common.utils.file',
            'common.utils.ip.utils', 'settings.api.chat', 'settings.api.slack',
            'notifications.backends.slack', 'authentication.views.slack',
        )
        # Execute fresh copies without replacing the classes Django has already registered.
        for name in modules:
            with self.subTest(module=name):
                spec = find_spec(name)
                if spec is None or spec.loader is None:
                    self.fail(f'Cannot load {name}')
                with patch.dict(sys.modules, dict.fromkeys(blocked)):
                    spec.loader.exec_module(module_from_spec(spec))

    def test_optional_inputs_do_not_need_phone_or_image_libraries(self) -> None:
        with patch.dict(sys.modules, {'phonenumbers': None, 'PIL': None}):
            self.assertIsNone(normalize_phone_number(None))
            self.assertIs(normalize_phone_number(False), False)
            self.assertEqual(normalize_phone_number(''), '')
            self.assertEqual(decode_icon_upload(None), '')
            upload = SimpleUploadedFile('record.pdf', b'pdf')
            self.assertEqual(validate_attachments([upload]), [upload])

    def test_loki_imports_connector_when_opening_the_tail_stream(self) -> None:
        client = LokiClient('https://example.invalid')
        with patch('websockets.sync.client.connect') as connect:
            client.create_tail_ws('a b').close()
        connect.assert_called_once_with('wss://example.invalid/loki/api/v1/tail?query=a+b&limit=100')
        connect.return_value.close.assert_called_once_with()

    def test_slack_resolves_client_on_backend_creation(self) -> None:
        with patch('common.sdk.im.slack.Slack') as client:
            self.assertIs(Slack().client, client.return_value)

    def test_chat_builds_an_http_client_only_for_a_configured_proxy(self) -> None:
        provider = Mock()
        proxy = 'http://example.invalid'
        with patch.dict(sys.modules, openai=provider, httpx=None):
            ChatAIProviderMixin.get_client({'base_url': None, 'api_key': '', 'proxy': ''})
            self.assertNotIn('http_client', provider.OpenAI.call_args.kwargs)
        with patch.dict(sys.modules, openai=provider), patch('httpx.Client') as client:
            ChatAIProviderMixin.get_client({'base_url': None, 'api_key': '', 'proxy': proxy})
            client.assert_called_once_with(proxy=proxy)
            self.assertIs(provider.OpenAI.call_args.kwargs['http_client'], client.return_value)
