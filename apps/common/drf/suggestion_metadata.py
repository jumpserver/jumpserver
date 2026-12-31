"""Describe list search sources without resolving permissions or reading any resources."""

from typing import TYPE_CHECKING, TypedDict

from django.db.models import Model

from .suggestions import COLUMNS, SuggestionListMixin

if TYPE_CHECKING:
    from rest_framework.views import APIView


class Suggestions(TypedDict, total=False):
    url: str
    params: dict[str, str | int]
    value: str
    label: str
    kind: str


def source(
    path: str = '', value: str = 'name', *, option: str = '', label: str = '', kind: str = '',
    **params: str | int,
) -> Suggestions:
    """No URL means the current list, retaining its node, folder and other fixed filters."""
    fields = f'{value},{label}' if label else value
    config: Suggestions = {
        'params': {'name_options': option or value, 'fields': fields, **params}, 'value': value,
    }
    if path:
        config['url'] = f'/api/v1/{path}/'
    if label:
        config['label'] = label
    if kind:
        config['kind'] = kind
    return config


USER = source('users/users')
USERNAME = source('users/users', 'username')
GROUP = source('users/groups')
ASSET = source('assets/assets')
ADDRESS = source('assets/assets', 'address')
ACCOUNT = source('accounts/accounts')
ACCOUNT_USERNAME = source('accounts/accounts', 'username')
ZONE = source('assets/zones')
PLATFORM = source('assets/platforms', kind='platform')
PLATFORM_ID = source('assets/platforms', 'id', label='name', kind='platform')
PROTOCOL = source('assets/protocols', 'value', option='protocol', label='label')
PROTOCOL_PAIRS = source(value='value', option='protocols', label='label', kind='protocol_pairs')
ROLE = source('rbac/roles', label='display_name')
SYSTEM_ROLE = source('rbac/system-roles', label='display_name')
ORG_ROLE = source('rbac/org-roles', label='display_name')

# An alias describes what its filter consumes. Never infer a resource URL from
# a user-supplied field or make a second OPTIONS call to discover its columns.
RELATED = {
    'groups': GROUP, 'user_group': GROUP,
    'user__name': USER, 'user__username': USERNAME, 'creator__name': USER,
    'org_roles': ORG_ROLE, 'system_roles': SYSTEM_ROLE, 'role__name': ROLE,
    'org_name': source('orgs/orgs'),
    'asset_name': ASSET, 'asset_address': ADDRESS, 'node_name': source('assets/nodes', 'value'),
    'account_name': ACCOUNT, 'account_username': ACCOUNT_USERNAME,
    'zone': ZONE, 'zone__name': ZONE, 'platform': PLATFORM, 'exclude_platform': PLATFORM,
    'platform__name': PLATFORM, 'protocol': PROTOCOL, 'protocols': PROTOCOL,
    'methods': source('terminal/components/connect-methods', 'value', option='methods', label='label',
                      flat=1, os='all'),
    'terminal': source('terminal/terminals'), 'app__name': source('terminal/virtual-apps'),
    'provider__name': source('terminal/app-providers'),
    'label__name': source('assets/labels'), 'label__value': source('assets/labels', 'value'),
}
AUTOMATIONS = {
    'push_account': 'push-account-automations', 'verify_account': 'verify-account-automations',
    'change_secret': 'change-secret-automations', 'gather_accounts': 'gather-account-automations',
    'check_account': 'check-account-automations', 'backup_account': 'account-backup-plans',
    'ping': 'ping-automations',
}


def add_suggestions(
    view: 'APIView', model: type[Model] | None, fields: dict[str, dict[str, object]],
) -> None:
    """Attach recipes only to filters advertised by this view, preserving fixed choices."""
    if not getattr(view, 'filter_suggestions', True):
        return
    label = model._meta.label if model else ''
    sources = RELATED.copy()
    if isinstance(view, SuggestionListMixin):
        for key in COLUMNS.get(label, ()):
            sources[key] = source(value=key)
    if label == 'rbac.Role':
        sources['name'] = source(label='display_name')
    if label == 'rbac.RoleBinding':
        sources['role__name'] = {
            'SystemRoleBindingViewSet': SYSTEM_ROLE, 'OrgRoleBindingViewSet': ORG_ROLE,
        }.get(type(view).__name__, ROLE)
    if label in ('assets.Asset', 'assets.Platform'):
        sources['protocols'] = PROTOCOL_PAIRS
    if label == 'assets.Platform':
        sources['name__startswith'] = source()
        for key in ('category', 'type'):
            sources[key] = source(value='value', label='label', option=key)
    if label == 'assets.PlatformProtocol':
        sources['name'] = PROTOCOL
    scoped_options = getattr(view, '_option_fields', None)
    if label == 'assets.Asset' and scoped_options:
        # These values must be projected from current grants, even for an admin.
        for key, column in scoped_options.items():
            sources[key] = source(value=column.split('__')[-1], option=key,
                                  kind='platform' if key == 'platform' else '')
    elif label == 'assets.Asset' and not isinstance(view, SuggestionListMixin):
        sources.update(name=ASSET, address=ADDRESS)
    if label == 'users.User' and not isinstance(view, SuggestionListMixin):
        sources.update(name=USER, username=USERNAME)
    if label == 'perms.AssetPermission':
        sources.update(username=USERNAME, address=ADDRESS, accounts=ACCOUNT_USERNAME)
        if not isinstance(view, SuggestionListMixin):
            sources['name'] = source('perms/asset-permissions')
    if label == 'ops.JobTemplate' and not isinstance(view, SuggestionListMixin):
        sources['name'] = source('ops/job-templates')
    if label == 'accounts.Account':
        sources['address'] = ADDRESS
        if not isinstance(view, SuggestionListMixin):
            sources.update(name=ACCOUNT, username=ACCOUNT_USERNAME)
    if label == 'accounts.AccountRisk':
        sources['username'] = ACCOUNT_USERNAME
    if label == 'xpack.CloudAssetBinding':
        sources.pop('account_name', None)
    if label in ('audits.FTPLog', 'terminal.Command'):
        sources.update(user=USER, asset=ASSET, account=ACCOUNT)
    if label in ('audits.PasswordChangeLog', 'audits.OperateLog'):
        sources.update(user=USER, change_by=USER)
    if label == 'audits.UserLoginLog' and type(view).__name__ != 'MyLoginLogViewSet':
        sources['username'] = USERNAME
    if label in ('accounts.ApplicationAudit', 'audits.IntegrationApplicationLog'):
        sources['service'] = source('accounts/integration-applications')
        sources['credential'] = source('accounts/application-credentials')
        sources.update(asset=ASSET, account=ACCOUNT)
    if 'automation_name' in fields:
        task = AUTOMATIONS.get(getattr(view, 'tp', ''), 'connectivity-automations')
        sources['automation_name'] = source(f'accounts/{task}')
    if fields.get('platform', {}).get('type') == 'integer':
        sources['platform'] = PLATFORM_ID

    for key, field in fields.items():
        if field['type'] != 'string' and not (key == 'platform' and field['type'] == 'integer'):
            continue
        variants = field.get('display_options')
        if isinstance(variants, list):
            # An ID variant remains an ID input. Separate aliases of the same
            # filter can use different columns without fetching the full object.
            if key in ('user', 'users', 'applicant_username_name'):
                sources[key] = USER
            elif key in ('assets', 'relevant_asset'):
                sources[key] = ASSET
            elif key == 'host':
                sources[key] = source('terminal/applet-hosts')
            for variant in variants:
                if variant['name'] == 'username' and sources.get(key) == USER:
                    variant['suggestions'] = USERNAME
                if variant['name'] == 'address':
                    variant['suggestions'] = source('terminal/applet-hosts', 'address') if key == 'host' else ADDRESS
        if key in sources:
            field['suggestions'] = sources[key]
