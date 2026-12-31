# ~*~ coding: utf-8 ~*~
import json
import os
import re
import shlex
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from itertools import pairwise
from typing import TYPE_CHECKING
from uuid import UUID

from django.utils.translation import gettext as _

from assets import const
from assets.clickhouse import CLICKHOUSE_HTTP_PROTOCOL
from .utils import escape_jinja2_syntax

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from accounts.automations.verify_account.manager import PersonalCredentialAccount
    from accounts.models import Account
    from assets.models import Asset, Platform, PlatformAutomation, Protocol

__all__ = ['JMSInventory']


def shell_join(args):
    return ' '.join(shlex.quote(str(arg)) for arg in args)


def escape_ssh_config_percent(value):
    return str(value).replace('%', '%%')


class JMSInventory:
    SSH_ANSIBLE_CONNECTIONS = frozenset(('ssh', 'paramiko', 'paramiko_ssh', 'smart'))
    PARAMIKO_ANSIBLE_CONNECTIONS = frozenset(('paramiko', 'paramiko_ssh'))

    def __init__(
            self, assets, account_policy='privileged_first',
            account_prefer='root,Administrator', host_callback=None,
            exclude_localhost=False, task_type=None, protocol=None,
            account_selector=None,
    ):
        """
        :param assets:
        :param account_prefer: account username name if not set use account_policy
        :param account_policy: privileged_only, privileged_first, skip
        """
        self.assets = self.clean_assets(assets)
        self.account_prefer = self.get_account_prefer(account_prefer)
        self.account_policy = account_policy
        self.host_callback = host_callback
        self.exclude_hosts = {}
        self.exclude_host_details = {}
        self.exclude_localhost = exclude_localhost
        self.task_type = task_type
        self.protocol = protocol
        self.account_selector = account_selector

    @staticmethod
    def clean_assets(assets: Iterable['Asset']) -> 'QuerySet[Asset]':
        from django.db.models import Prefetch
        from assets.models import Asset, Platform

        asset_ids = [asset.id for asset in assets]
        platforms = Platform.objects.select_related('automation')
        return Asset.objects.filter(id__in=asset_ids, is_active=True).prefetch_related(
            Prefetch('platform', queryset=platforms), 'zone',
        )

    @staticmethod
    def get_username(asset, account):
        # 目录服务账号使用 UPN (user@domain) 登录，与 koko 保持一致
        if asset.category == const.Category.DS or account.is_ds_account():
            return account.full_username
        return account.username

    @staticmethod
    def group_by_platform(assets):
        groups = defaultdict(list)
        for asset in assets:
            groups[asset.platform].append(asset)
        return groups

    @staticmethod
    def get_gateway_ssh_settings(gateway):
        platform = gateway.platform
        try:
            protocol = platform.protocols.get(name='ssh')
        except platform.protocols.model.DoesNotExist:
            return {}
        return protocol.setting

    @staticmethod
    def _quote_paramiko_proxy_arg(value):
        # Paramiko expands %h/%p/%r with str.replace() before shlex.split() and
        # does not unescape %%. Splitting literal %h/%p/%r with an empty ''
        # shell-quote boundary prevents str.replace() expansion while preserving
        # the exact token after shlex.split().
        parts = re.split(r'(?<=%)(?=[hpr])', str(value))
        return "''".join(shlex.quote(part) for part in parts)

    def make_proxy_command(self, gateway, path_dir, ansible_connection='ssh'):
        use_paramiko = ansible_connection in self.PARAMIKO_ANSIBLE_CONNECTIONS
        format_arg = (lambda v: str(v)) if use_paramiko else escape_ssh_config_percent
        gateway_target = "{}@{}".format(
            format_arg(gateway.username),
            format_arg(gateway.address),
        )
        proxy_command_args = [
            "ssh", "-o", "Port={}".format(format_arg(gateway.port)),
            "-o", "StrictHostKeyChecking=no",
        ]

        if gateway.private_key:
            proxy_command_args.extend([
                "-i", format_arg(gateway.get_private_key_path(path_dir))
            ])

        setting = self.get_gateway_ssh_settings(gateway)
        if setting.get('nc', False):
            target_args = ["--", gateway_target, "nc", "-w", "10", "%h", "%p"]
        else:
            target_args = ["-W", "%h:%p", "-q", "--", gateway_target]
        proxy_command_args.extend(target_args)

        if gateway.password:
            # Keep secrets out of both sshpass and its parent SSH command line.
            with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', prefix='.gateway-password-', dir=path_dir, delete=False,
            ) as password_file:
                password_file.write(gateway.password)
            proxy_command_args = [
                "sshpass", "-f", format_arg(password_file.name), *proxy_command_args,
            ]

        if use_paramiko:
            placeholders = frozenset(('%h', '%p', '%h:%p'))
            joined_args = ' '.join(
                arg if arg in placeholders else self._quote_paramiko_proxy_arg(arg)
                for arg in proxy_command_args
            )
        else:
            joined_args = shell_join(proxy_command_args)
        proxy_command_value = "ProxyCommand=" + joined_args
        return {"ansible_ssh_common_args": "-o " + shlex.quote(proxy_command_value)}

    def make_account_ansible_vars(self, asset, account, path_dir):
        username = self.get_username(asset, account)
        var = {
            'ansible_user': escape_jinja2_syntax(username),
        }
        if not account.secret:
            return var

        if account.secret_type == 'password':
            var['ansible_password'] = escape_jinja2_syntax(account.secret)
        elif account.secret_type == 'ssh_key':
            var['ansible_ssh_private_key_file'] = account.get_private_key_path(path_dir)
        return var

    @staticmethod
    def make_custom_become_ansible_vars(account, su_from_auth, path_dir):
        # remote_client uses become_* for the initial SSH credential and
        # login_* for the account reached after su/sudo. This is intentionally
        # different from Ansible's variable naming.
        su_method = su_from_auth['ansible_become_method']
        su_from = account.su_from
        su_from_password = (
            escape_jinja2_syntax(su_from.secret)
            if su_from.secret_type == 'password'
            else None
        )
        var = {
            'jms_custom_become': True,
            'jms_custom_become_method': su_method,
            'jms_custom_become_user': escape_jinja2_syntax(su_from.full_username),
            'jms_custom_become_password': su_from_password,
            'jms_custom_become_private_key_path': (
                su_from.get_private_key_path(path_dir)
            ),
        }
        return var

    @staticmethod
    def make_protocol_setting_vars(host, protocols):
        asset = host['jms_asset']
        spec = asset.get('spec_info', {})
        if asset.get('type') == 'clickhouse' and spec.get('use_ssl'):
            # The native module needs PEM contents before the host callback converts them to paths.
            spec = {**spec, **escape_jinja2_syntax(asset.get('secret_info', {}))}
        options = {key: spec.get(key) for key in (
            'use_ssl', 'allow_invalid_cert', 'ca_cert', 'client_cert', 'client_key',
        ) if spec.get(key) is not None}
        options['server_name'] = asset.get('origin_address', asset['address'])
        options['tenant_mode'] = 'mysql'
        asset['database_options'] = options
        # 针对协议的特殊处理
        for p in protocols:
            if p.name == 'mysql':
                setting = getattr(p, 'setting', {}) or {}
                options['tenant_mode'] = setting.get('tenant_mode', 'mysql')
            if p.name == 'ssh':
                if hasattr(p, 'setting'):
                    setting = getattr(p, 'setting')
                    host['jms_asset']['old_ssh_version'] = setting.get('old_ssh_version', False)
            if p.name == 'sqlserver':
                if hasattr(p, 'setting'):
                    setting = getattr(p, 'setting')
                    encryption = setting.get('encrypt', True)
                    version = setting.get('version', ">=2014")
                    if version == '<2014':
                        host['jms_asset']['tds_version'] = '7.0'
                    if not encryption:
                        host['jms_asset']['encryption'] = 'off'
            if p.name == 'oracle':
                setting = getattr(p, 'setting', {}) or {}
                host['jms_asset']['oracle_sysdba'] = setting.get('sysdba', False)
                host['jms_asset']['oracle_change_secret_with_old_password'] = (
                    setting.get('change_secret_with_old_password', False)
                )
            if p.name == 'mongodb':
                setting = getattr(p, 'setting', {}) or {}
                connection_options = {
                    'serverSelectionTimeoutMS': 15000,
                    'connectTimeoutMS': 15000,
                }
                raw_options = setting.get('connection_options', '') or ''
                for item in str(raw_options).split('&'):
                    key, separator, value = item.partition('=')
                    key = key.strip()
                    if separator and key:
                        connection_options[key] = value.strip()

                # Certificate validation is controlled by the asset setting,
                # not by the free-form connection options.
                connection_options['tlsAllowInvalidHostnames'] = bool(
                    host['jms_asset']['spec_info'].get(
                        'allow_invalid_cert', False
                    )
                )
                auth_source = str(
                    setting.get('auth_source') or 'admin'
                ).strip()
                host['jms_asset']['mongodb_auth_source'] = (
                    auth_source or 'admin'
                )
                host['jms_asset']['mongodb_connection_options'] = [
                    connection_options
                ]
            if p.name == 'ldap':
                setting = getattr(p, 'setting', {}) or {}
                host['jms_asset']['ldap_security'] = (
                    setting.get('security') or 'ldaps'
                )
                host['jms_asset']['ldap_allow_invalid_cert'] = bool(
                    setting.get('allow_invalid_cert', False)
                )
                host['jms_asset']['ldap_tls_server_name'] = escape_jinja2_syntax(
                    str(setting.get('tls_server_name') or '').strip()
                )
                host['jms_asset']['ldap_ca_cert'] = escape_jinja2_syntax(
                    str(setting.get('ca_cert') or '').strip()
                )

    def make_account_vars(self, host, asset, account, automation, protocol, platform, gateway, path_dir,
                          ansible_config):
        from accounts.const import AutomationTypes
        if not account:
            host['error'] = _("No account available")
            return host

        port = protocol.port if protocol else 22
        host['ansible_host'] = asset.address
        host['ansible_port'] = port

        su_from = account.su_from
        if platform.su_enabled and su_from:
            su_from_auth = account.get_ansible_become_auth(path_dir=path_dir)
            host.update(su_from_auth)
            host.update(self.make_custom_become_ansible_vars(account, su_from_auth, path_dir))
        elif platform.su_enabled and not su_from and \
                self.task_type in (AutomationTypes.change_secret, AutomationTypes.push_account):
            host.update(self.make_account_ansible_vars(asset, account, path_dir))
            if platform.type not in ["windows", "windows_ad"]:
                become_method = platform.ansible_become_method
                login_username = self.get_username(asset, account)
                is_root = login_username.lower() == 'root'

                if become_method == 'su' and not is_root:
                    host['error'] = _(
                        "The platform uses su, but the directly connected "
                        "account does not have a target root credential. "
                        "Configure su_from or use a root account."
                    )
                elif not is_root:
                    host['ansible_become'] = True
                    host['ansible_become_method'] = become_method
                    if become_method == 'sudo':
                        # sudo authenticates the directly connected account.
                        host['ansible_become_user'] = 'root'
                    if account.secret_type == 'password':
                        host['ansible_become_password'] = (
                            escape_jinja2_syntax(account.secret)
                        )
        else:
            host.update(self.make_account_ansible_vars(asset, account, path_dir))

        if platform.is_huawei():
            host['ansible_connection'] = 'network_cli'
            host['ansible_network_os'] = 'ce'

        if gateway:
            ansible_connection = host.get('ansible_connection', 'ssh')
            if ansible_connection in ('local', 'winrm', 'rdp'):
                host['jms_gateway'] = {
                    'address': gateway.address, 'port': gateway.port,
                    'username': gateway.username, 'secret': gateway.password,
                    'private_key_path': gateway.get_private_key_path(path_dir)
                }
                host['jms_asset']['port'] = port
            else:
                ansible_ssh_common_args = self.make_proxy_command(
                    gateway, path_dir, ansible_connection=ansible_connection,
                )
                host['jms_asset'].update(ansible_ssh_common_args)
                host.update(ansible_ssh_common_args)

    def get_primary_protocol(self, ansible_config, protocols):
        invalid_protocol = type('protocol', (), {'name': 'null', 'port': 0})
        ansible_connection = ansible_config.get('ansible_connection')
        # 数值越小，优先级越高，若用户在 ansible_config 中配置了，则提高用户配置方式的优先级
        protocol_priority = {'ssh': 10, 'winrm': 9, ansible_connection: 1}
        if ansible_connection in self.PARAMIKO_ANSIBLE_CONNECTIONS:
            protocol_priority['ssh'] = 1
        if self.protocol:
            protocol_priority.update({self.protocol: 0})
        protocol_sorted = sorted(
            (p for p in protocols if p.name != CLICKHOUSE_HTTP_PROTOCOL),
            key=lambda p: protocol_priority.get(p.name, 999),
        )
        protocol = protocol_sorted[0] if protocol_sorted else invalid_protocol
        return protocol

    @staticmethod
    def fill_ansible_config(ansible_config, protocol):
        if protocol.name == 'ssh':
            if ansible_config.get('ansible_connection') not in JMSInventory.SSH_ANSIBLE_CONNECTIONS:
                ansible_config['ansible_connection'] = protocol.name
        elif protocol.name in ('winrm', 'rdp'):
            ansible_config['ansible_connection'] = protocol.name
        if protocol.name == 'ldap':
            # LDAP methods run local Python modules; gateways tunnel the port.
            ansible_config['ansible_connection'] = 'local'
        if protocol.name == 'winrm':
            if protocol.setting.get('use_ssl', False):
                ansible_config['ansible_winrm_scheme'] = 'https'
                ansible_config['ansible_winrm_server_cert_validation'] = 'ignore'
            else:
                ansible_config['ansible_winrm_scheme'] = 'http'
            ansible_config['ansible_winrm_transport'] = 'ntlm'
            ansible_config['ansible_winrm_connection_timeout'] = 120
        return ansible_config

    def asset_to_host(
        self, asset: 'Asset', account: 'Account | PersonalCredentialAccount | None',
        automation: 'PlatformAutomation', protocols: 'Iterable[Protocol]', platform: 'Platform', path_dir: str,
    ) -> dict:
        from accounts.const import SecretType

        name = re.sub(r'[ \[\]/]', '_', asset.name)
        host: dict = {'name': name}
        if account is None:
            host['error'] = _('No account available')
            return host
        if self.task_type == const.AutomationTypes.ping and (
            account.secret_type == SecretType.SSH_CERTIFICATE
            or (platform.su_enabled and account.su_from and account.su_from.secret_type == SecretType.SSH_CERTIFICATE)
        ):
            host['error'] = _('Asset connectivity tests do not currently support SSH certificate authentication.')
            return host

        try:
            ansible_config = dict(automation.ansible_config)
        except (AttributeError, TypeError):
            ansible_config = {}

        protocol = self.get_primary_protocol(ansible_config, protocols)

        tp, category = asset.type, asset.category

        secret_info = {k: v for k, v in asset.secret_info.items() if v}
        username = self.get_username(asset, account)
        host.update({
            'local_python_interpreter': sys.executable,
            'jms_asset': {
                'id': str(asset.id), 'name': asset.name, 'address': asset.address,
                'type': tp, 'category': category,
                'protocol': protocol.name, 'port': protocol.port,
                'spec_info': escape_jinja2_syntax(asset.spec_info),
                'secret_info': secret_info,
                'protocols': [{'name': p.name, 'port': p.port} for p in protocols],
                'origin_address': asset.address
            },
            'jms_account': {
                'id': str(account.id),
                'name': escape_jinja2_syntax(account.name),
                'username': escape_jinja2_syntax(username),
                'privileged': account.privileged,
                'secret': escape_jinja2_syntax(account.secret),
                'secret_type': account.secret_type, 'private_key_path': account.get_private_key_path(path_dir)
            } if account else None
        })

        self.make_protocol_setting_vars(host, protocols)
        host_protocols = host['jms_asset']['protocols']
        host['jms_asset'].update({f"{p['name']}_port": p['port'] for p in host_protocols})
        if host['jms_account'] and tp == 'oracle':
            use_sysdba = (
                account.privileged and
                host['jms_asset'].get('oracle_sysdba', False)
            )
            host['jms_account']['mode'] = 'sysdba' if use_sysdba else None
            host['jms_asset']['database_options']['sysdba'] = bool(use_sysdba)

        ansible_config = self.fill_ansible_config(ansible_config, protocol)
        host.update(ansible_config)

        gateway = None
        if not asset.is_gateway and asset.zone:
            gateway = asset.zone.select_gateway()

        self.make_account_vars(
            host, asset, account, automation, protocol, platform, gateway, path_dir, ansible_config
        )
        return host

    @staticmethod
    def _account_rank(account: 'Account') -> tuple[bool, int, datetime]:
        connectivity_score = {'ok': 2, '-': 1, 'err': 0}
        return account.privileged, connectivity_score.get(account.connectivity, 0), account.date_updated

    @staticmethod
    def sorted_accounts(accounts: Iterable['Account']) -> list['Account']:
        return sorted(accounts, key=JMSInventory._account_rank, reverse=True)

    @staticmethod
    def _load_account_sources(
        assets: Iterable['Asset'],
    ) -> tuple[dict[UUID, set[UUID]], dict[UUID, list['Account']]]:
        from accounts.models import Account
        from assets.models import DirectoryService

        source_ids = {asset.pk: {asset.pk} for asset in assets}
        all_ids = set(source_ids)
        # Use the directory manager just as Asset.joined_dir_svcs does, keeping
        # its organization filter. A directory can be shared by many hosts.
        links = DirectoryService.objects.filter(assets__in=source_ids).values_list('assets__id', 'pk')
        for asset_id, directory_id in links:
            source_ids[asset_id].add(directory_id)
            all_ids.add(directory_id)

        accounts = Account.objects.filter(asset_id__in=all_ids, is_active=True).prefetch_related(
            'asset__platform', 'asset__ds', 'su_from__asset__platform', 'su_from__asset__ds',
        )
        by_source = defaultdict(list)
        for account in accounts:
            by_source[account.asset.pk].append(account)
        return source_ids, by_source

    def get_asset_sorted_accounts(self, asset: 'Asset') -> list['Account']:
        if getattr(self, '_building_hosts', False):
            if self._batch_accounts is None:
                self._batch_accounts = self._load_account_sources(self.assets)
            sources, accounts = self._batch_accounts
            candidates = self.sorted_accounts(
                a for source_id in sources[asset.pk] for a in accounts[source_id]
            )
            # The original query has no ORDER BY. Keep its choice when the
            # rank alone cannot distinguish two credentials.
            if not any(self._account_rank(a) == self._account_rank(b) for a, b in pairwise(candidates)):
                return candidates
        return self.sorted_accounts(asset.all_accounts.filter(is_active=True))

    @staticmethod
    def get_account_prefer(account_prefer):
        account_usernames = []
        if isinstance(account_prefer, str) and account_prefer:
            account_usernames = list(map(lambda x: x.lower(), account_prefer.split(',')))
        return account_usernames

    def get_refer_account(self, accounts):
        account = None
        if accounts:
            account = list(filter(
                lambda a: a.username.lower() in self.account_prefer, accounts
            ))
            account = account[0] if account else None
        return account

    def select_account(self, asset):
        if self.account_selector is not None:
            return self.account_selector(asset)
        accounts = self.get_asset_sorted_accounts(asset)
        if not accounts:
            return None

        refer_account = self.get_refer_account(accounts)
        if refer_account:
            return refer_account

        account_selected = accounts[0]
        if self.account_policy == 'skip':
            return None
        elif self.account_policy == 'privileged_first':
            return account_selected
        elif self.account_policy == 'privileged_only' and account_selected.privileged:
            return account_selected
        else:
            return None

    @staticmethod
    def _get_protocols_by_asset(platform_assets: dict['Platform', list['Asset']]) -> dict[UUID, list['Protocol']]:
        from assets.models import PlatformProtocol, Protocol

        platforms = {asset.pk: platform.pk for platform, assets in platform_assets.items() for asset in assets}
        settings = {
            (platform_id, name): setting for platform_id, name, setting in
            PlatformProtocol.objects.filter(platform__in=platform_assets).values_list('platform_id', 'name', 'setting')
        }
        by_asset = defaultdict(list)
        for protocol in Protocol.objects.filter(asset__in=platforms):
            asset_id = getattr(protocol, 'asset_id')
            protocol.setting = settings.get((platforms[asset_id], protocol.name), {})
            by_asset[asset_id].append(protocol)
        return by_asset

    def _generate_hosts(self, path_dir: str) -> list[dict]:
        from django.db.models import prefetch_related_objects

        hosts = []
        platform_assets = self.group_by_platform(self.assets)
        protocols_by_asset = self._get_protocols_by_asset(platform_assets)

        for platform, assets in platform_assets.items():
            if platform.category in const.Category.values:
                prefetch_related_objects(assets, platform.category)
            automation = platform.automation
            for asset in assets:
                protocols = protocols_by_asset[asset.pk]
                account = self.select_account(asset)
                host = self.asset_to_host(asset, account, automation, protocols, platform, path_dir)

                if not automation.ansible_enabled:
                    host['error'] = _('Ansible disabled')

                if self.host_callback is not None:
                    host = self.host_callback(
                        host, asset=asset, account=account,
                        platform=platform, automation=automation,
                        path_dir=path_dir
                    )

                if (
                        isinstance(host, dict)
                        and host.get('error')
                        and 'jms_asset' not in host
                ):
                    host['jms_asset'] = {
                        'id': str(asset.id),
                        'name': asset.name,
                        'address': asset.address,
                    }

                if isinstance(host, list):
                    hosts.extend(host)
                else:
                    hosts.append(host)

        return hosts

    def _build_hosts(self, path_dir: str) -> list[dict]:
        self._building_hosts = True
        self._batch_accounts: tuple[dict[UUID, set[UUID]], dict[UUID, list['Account']]] | None = None
        try:
            return self._generate_hosts(path_dir)
        finally:
            self._building_hosts = False
            self._batch_accounts = None

    def get_classified_hosts(self, path_dir: str) -> dict:
        hosts = self._build_hosts(path_dir)
        runnable_hosts = []
        error_hosts = []
        # 分类主机
        for host in hosts:
            if host.get('error'):
                self.exclude_hosts[host['name']] = host['error']
                self.exclude_host_details[host['name']] = host
                error_hosts.append({
                    'name': host['name'],
                    'id': host.get('jms_asset', {}).get('id'),
                    'error': host['error']
                })
            else:
                runnable_hosts.append({
                    'name': host['name'],
                    'ip': host.get('ansible_host', ''),
                    'id': host.get('jms_asset', {}).get('id')
                })
        result = {
            'runnable': runnable_hosts,
            'error': error_hosts,
        }
        return result

    def generate(self, path_dir: str) -> dict:
        hosts = self._build_hosts(path_dir)
        exclude_hosts = list(filter(lambda x: x.get('error'), hosts))
        if exclude_hosts:
            print(_("Skip hosts below:"))
            for i, host in enumerate(exclude_hosts, start=1):
                print("{}: [{}] \t{}".format(i, host['name'], host['error']))
                self.exclude_hosts[host['name']] = host['error']
                self.exclude_host_details[host['name']] = host
        hosts = list(filter(lambda x: not x.get('error'), hosts))
        data = {'all': {'hosts': {}}}
        for host in hosts:
            name = host.pop('name')
            data['all']['hosts'][name] = host
        if not self.exclude_localhost:
            data['all']['hosts'].update({
                'localhost': {
                    'ansible_host': '127.0.0.1',
                    'ansible_connection': 'local'
                }
            })
        return data

    def write_to_file(self, path):
        path_dir = os.path.dirname(path)
        if not os.path.exists(path_dir):
            os.makedirs(path_dir, 0o700, True)
        data = self.generate(path_dir)
        with open(path, 'w') as f:
            f.write(json.dumps(data, indent=4))
        os.chmod(path, 0o600)
