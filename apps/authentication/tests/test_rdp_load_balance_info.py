from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

from django.test import SimpleTestCase

from authentication.api.connection_token import RDPFileClientProtocolURLMixin
from terminal.connect_methods import NativeClient


class RDPLoadBalanceFileTests(SimpleTestCase):
    @staticmethod
    def _build_token_and_view(connect_method: str, rdp_setting: Any) -> tuple[Any, Any]:
        preference = Mock()
        preference.get_value.side_effect = lambda name, **kw: kw['default']
        asset = Mock(name='RDS-Farm')
        rdp_protocol = None if rdp_setting is False else SimpleNamespace(setting=rdp_setting)
        asset.platform.protocols.filter.return_value.first.return_value = rdp_protocol
        token = SimpleNamespace(
            id='token-1',
            asset=asset,
            connect_method=connect_method,
            connect_options={'resolution': 'auto'},
            user=SimpleNamespace(username='alice', preference=preference),
            get_remote_app_option=lambda: {'remoteapplicationmode:i': '1'},
        )
        view: Any = RDPFileClientProtocolURLMixin()
        view.request = SimpleNamespace(query_params={})
        view.get_smart_endpoint = Mock(return_value=SimpleNamespace(host='razor.example.com', rdp_port=3389))
        view._try_sign_rdp_content = lambda content: content
        return token, view

    def test_mstsc_includes_valid_load_balance_info(self):
        token, view = self._build_token_and_view(
            NativeClient.mstsc,
            {'console': True, 'load_balance_info': 'tsv://MS Terminal Services Plugin.1.RDS-Lab'},
        )
        _, content = view.get_rdp_file_info(token)
        self.assertIn('administrative session:i:1\n', content)
        self.assertIn('loadbalanceinfo:s:tsv://MS Terminal Services Plugin.1.RDS-Lab\n', content)

    def test_remote_app_and_invalid_or_empty_settings_omit_load_balance_info(self):
        cases = (
            ('chrome', {'load_balance_info': 'tsv://MS Terminal Services Plugin.1.RDS-Lab'}),
            (NativeClient.mstsc, {'load_balance_info': ''}),
            (NativeClient.mstsc, None),
            (NativeClient.mstsc, {'load_balance_info': 'RDS-Lab'}),
            (NativeClient.mstsc, {'load_balance_info': 'tsv://RDS-Lab\nalternate shell:s:cmd.exe'}),
        )
        for method, rdp_setting in cases:
            with self.subTest(method=method, rdp_setting=rdp_setting):
                token, view = self._build_token_and_view(method, rdp_setting)
                _, content = view.get_rdp_file_info(token)
                self.assertNotIn('loadbalanceinfo:s:', content)

    def test_rdp_signing_collects_load_balance_info_in_signscope(self):
        names, lines = RDPFileClientProtocolURLMixin._collect_rdp_sign_lines([
            'full address:s:razor.example.com:3389',
            'loadbalanceinfo:s:tsv://MS Terminal Services Plugin.1.RDS-Lab',
        ])
        self.assertIn('LoadBalanceInfo', names)
        self.assertIn('loadbalanceinfo:s:tsv://MS Terminal Services Plugin.1.RDS-Lab', lines)
