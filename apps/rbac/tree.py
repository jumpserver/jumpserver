#!/usr/bin/python
from typing import Callable

from django.apps import apps
from django.conf import settings
from django.db.models import F
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _, gettext, get_language
from treelib import Tree
from treelib.exceptions import NodeIDAbsentError

from common.tree import TreeNode
from reports.audit_contract import THEME_PERMISSIONS
from .const import LEGACY_REPORT_PERMISSION_CODENAMES
from .models import Permission, ContentType

# 根节点
root_node_data = {
    'id': '$ROOT$',
    'name': _('All permissions'),
    'title': _('All permissions'),
    'pId': '',
}

# 第二层 view 节点，手动创建的
view_nodes_data = [
    {'id': 'view_console', 'name': _('Console view')},
    {'id': 'view_pam', 'name': _('Pam view')},
    {'id': 'view_workbench', 'name': _('Workbench view')},
    {'id': 'view_audit', 'name': _('Audit view')},
    {'id': 'view_setting', 'name': _('System setting')},
    {'id': 'view_other', 'name': _('Other')},
]

# 第三层 app 节点，手动创建
app_nodes_data = [
    {'id': 'users', 'view': 'view_console'},
    {'id': 'assets', 'view': 'view_console'},
    {'id': 'accounts', 'name': _('Accounts'), 'view': 'view_console'},
    {'id': 'perms', 'view': 'view_console'},
    {'id': 'terminal', 'name': _('Session audits'), 'view': 'view_audit'},
    {'id': 'audits', 'view': 'view_audit'},
    {'id': 'rbac', 'view': 'view_console'},
    {'id': 'settings', 'view': 'view_setting'},
    {'id': 'chat_ai', 'name': _('Chat AI'), 'view': 'view_setting'},
    {'id': 'tickets', 'view': 'view_other'},
    {'id': 'labels', 'view': 'view_console'},
    {'id': 'authentication', 'view': 'view_other'},
    {'id': 'ops', 'view': 'view_workbench'},
]

# 额外其他节点，可以在不同的层次，需要指定父节点，可以将一些 model 归类到这个节点下面
extra_nodes_data = [
    {"id": "cloud_import", "name": _("Cloud import"), "pId": "assets"},
    {"id": "account_node", "name": _("Accounts"), "pId": "view_pam"},
    {"id": "account_risk_node", "name": _("Account risk"), "pId": "view_pam"},
    {"id": "backup_account_node", "name": _("Backup account"), "pId": "view_pam"},
    {"id": "gather_account_node", "name": _("Gather account"), "pId": "view_pam"},
    {"id": "push_account_node", "name": _("Push account"), "pId": "view_pam"},
    {"id": "account_change_plan_node", "name": _("Account change secret"), "pId": "view_pam"},
    {"id": "connectivity_node", "name": _("Connectivity"), "pId": "view_pam"},
    {'id': "my_assets", "name": _("My assets"), "pId": "view_workbench"},
    {'id': "operation_center", "name": _('App ops'), "pId": "view_workbench"},
    {'id': "notifications", "name": _("Notifications"), "pId": "view_setting"},
    {'id': "features", "name": _("Feature"), "pId": "view_setting"},
    {'id': "authentication_setting", "name": _("Authentication"), "pId": "view_setting"},
    {'id': "storage", "name": _("Storage"), "pId": "view_setting"},
    {'id': "components", "name": _("Component"), "pId": "view_setting"},
    {'id': "remote_app", "name": _("Applet"), "pId": "view_setting"},
    {'id': "security", "name": _("Security"), "pId": "view_setting"},
    {'id': "appearance", "name": _("Appearance"), "pId": "view_setting"},
    {'id': "system_tools", "name": _("System tools"), "pId": "view_setting"},
    {'id': "tasks", "name": _("Task"), "pId": "view_setting"},
    {'id': "license", "name": _("License"), "pId": "view_setting"},
    {'id': "other", "name": _("Other"), "pId": "view_setting"},
    {'id': "job_audit", "name": _("Job audit"), "pId": "view_audit"},
    {'id': "report_node", "name": _("Report"), "pId": "view_audit"},
    {'id': 'audit_report_node', 'name': _('Audit reports'), 'pId': 'report_node'},
]

# A rename may leave permissions on the old content type when the new one
# already exists. Both records represent the same RBAC permission.
model_id_aliases = {'xpack.account': 'xpack.cloudaccount'}

# 将 model 放到其它节点下，而不是本来的 app 中
special_pid_mapper = {
    'common.permission': 'view_other',
    'acls.commandfilteracl': 'perms',
    'acls.clipboardacl': 'perms',
    'acls.commandgroup': 'perms',
    'acls.loginacl': 'perms',
    'acls.loginassetacl': 'perms',
    'acls.connectmethodacl': 'perms',
    'acls.datamaskingrule': 'perms',
    'xpack.cloudaccount': 'cloud_import',
    'xpack.syncinstancedetail': 'cloud_import',
    'xpack.syncinstancetask': 'cloud_import',
    'xpack.syncinstancetaskexecution': 'cloud_import',
    'xpack.strategy': 'cloud_import',
    'xpack.strategyaction': 'cloud_import',
    'xpack.strategyrule': 'cloud_import',
    'accounts.account': 'account_node',
    'accounts.accounttemplate': 'account_node',
    'accounts.accountrisk': 'account_risk_node',
    'accounts.checkaccountengine': 'account_risk_node',
    'accounts.checkaccountautomation': 'account_risk_node',
    'accounts.checkaccountexecution': 'account_risk_node',
    'accounts.view_accountsession': 'view_pam',
    'accounts.view_accountactivity': 'view_pam',
    'accounts.integrationapplication': 'view_pam',
    'accounts.virtualaccount': 'view_pam',
    'accounts.backupaccountautomation': 'backup_account_node',
    'accounts.view_backupaccountexecution': 'backup_account_node',
    'accounts.add_backupaccountexecution': 'backup_account_node',
    "accounts.pushaccountautomation": "push_account_node",
    "accounts.view_pushaccountexecution": "push_account_node",
    "accounts.add_pushaccountexecution": "push_account_node",
    'accounts.view_pushsecretrecord': 'push_account_node',
    "accounts.gatheredaccount": "gather_account_node",
    "accounts.gatheraccountsautomation": "gather_account_node",
    "accounts.view_gatheraccountsexecution": "gather_account_node",
    "accounts.add_gatheraccountsexecution": "gather_account_node",
    "accounts.changesecretautomation": "account_change_plan_node",
    "accounts.view_changesecretexecution": "account_change_plan_node",
    "accounts.add_changesecretexecution": "account_change_plan_node",
    "accounts.view_changesecretrecord": "account_change_plan_node",
    'assets.pingautomation': 'connectivity_node',
    'assets.view_pingexecution': 'connectivity_node',
    'assets.add_pingexecution': 'connectivity_node',
    'accounts.verifyaccountautomation': 'connectivity_node',
    'accounts.view_verifyaccountexecution': 'connectivity_node',
    'accounts.add_verifyaccountexecution': 'connectivity_node',
    'audits.ftplog': 'terminal',
    'chat_ai.auditconversation': 'audits',
    'perms.view_myassets': 'my_assets',
    'ops.job': 'operation_center',
    'ops.adhoc': 'operation_center',
    'ops.playbook': 'operation_center',
    'ops.jobexecution': 'operation_center',
    "rbac.view_console": "view_console",
    "rbac.view_audit": "view_audit",
    "rbac.view_usercredential": "view_audit",
    "report_node": "view_audit",
    "rbac.view_pam": "view_pam",
    'audits.usersession': 'view_audit',
    'audits.ticketaudit': 'view_audit',
    "rbac.view_workbench": "view_workbench",
    "rbac.view_webterminal": "view_workbench",
    "rbac.view_filemanager": "view_workbench",
    "rbac.view_systemtools": "view_workbench",
    'tickets.view_ticket': 'tickets',
    "audits.joblog": "job_audit",
    'oauth2_provider.accesstoken': 'authentication',
}


if settings.XPACK_ENABLED and settings.JDMC_ENABLED:
    view_nodes_data.append({'id': 'view_jdmc', 'name': _('JDMC console')})
    special_pid_mapper["rbac.view_jdmc"] = "view_jdmc"


special_setting_pid_mapper = {
    'rbac.view_auditreport': 'audit_report_node',
    'rbac.view_activityreport': 'audit_report_node',
    'rbac.view_securityreport': 'audit_report_node',
    'rbac.view_inventoryreport': 'audit_report_node',
    'rbac.view_accountreport': 'audit_report_node',
    "settings.change_email": "notifications",
    "settings.change_sms": "notifications",
    "settings.change_systemmsgsubscription": "notifications",
    "settings.change_announcement": "features",
    "settings.change_ticket": "features",
    "settings.change_ops": "features",
    "settings.change_vault": "features",
    "settings.change_chatai": "features",
    "settings.change_virtualapp": "features",
    "settings.change_auth": "authentication_setting",
    "terminal.replaystorage": "storage",
    "terminal.commandstorage": "storage",
    'terminal.applet': 'remote_app',
    'terminal.applethost': 'remote_app',
    'terminal.appletpublication': 'remote_app',
    'terminal.applethostdeployment': 'remote_app',
    "terminal.virtualapp": "remote_app",
    "terminal.virtualapppublication": "remote_app",
    "terminal.appprovider": "remote_app",
    "settings.change_terminal": "components",
    "terminal.terminal": "components",
    "terminal.endpoint": "components",
    "terminal.endpointrule": "components",
    "terminal.status": "components",
    "settings.change_security": "security",
    "settings.change_interface": "appearance",
    "terminal.task": "tasks",
    'ops.celerytask': 'tasks',
    'ops.view_celerytaskexecution': 'tasks',
    'ops.view_taskmonitor': 'tasks',
    'ops.stop_taskmonitor': 'tasks',
    "settings.change_clean": "tasks",
    "settings.change_license": "license",
    'orgs.organization': 'view_setting',
    "settings.view_setting": "view_setting",
    "settings.change_basic": "view_setting",
    "settings.change_systemtools": "system_tools",
    "settings.change_other": "other",
}

special_pid_mapper.update(special_setting_pid_mapper)

verbose_name_mapper = {
    'terminal.agentapplication': _('Agent application'),
    'terminal.view_agentapplication': format_lazy(_('{} Agent application'), _('View')),
    'terminal.add_agentapplication': format_lazy(_('{} Agent application'), _('Create')),
    'terminal.change_agentapplication': format_lazy(_('{} Agent application'), _('Update')),
    'terminal.delete_agentapplication': format_lazy(_('{} Agent application'), _('Delete')),
    'terminal.agentsession': _('Agent session'),
    'terminal.view_agentsession': format_lazy(_('{} Agent session'), _('View')),
    'terminal.add_agentsession': format_lazy(_('{} Agent session'), _('Create')),
    'terminal.change_agentsession': format_lazy(_('{} Agent session'), _('Update')),
    'terminal.delete_agentsession': format_lazy(_('{} Agent session'), _('Delete')),
    'terminal.agentaction': _('Agent action'),
    'terminal.view_agentaction': format_lazy(_('{} Agent action'), _('View')),
    'terminal.add_agentaction': format_lazy(_('{} Agent action'), _('Create')),
    'terminal.change_agentaction': format_lazy(_('{} Agent action'), _('Update')),
    'terminal.delete_agentaction': format_lazy(_('{} Agent action'), _('Delete')),
    'terminal.agentevent': _('Agent event'),
    'terminal.view_agentevent': format_lazy(_('{} Agent event'), _('View')),
    'terminal.add_agentevent': format_lazy(_('{} Agent event'), _('Create')),
    'terminal.change_agentevent': format_lazy(_('{} Agent event'), _('Update')),
    'terminal.delete_agentevent': format_lazy(_('{} Agent event'), _('Delete')),
    'terminal.agentoauthbinding': _('Agent OAuth binding'),
    'terminal.view_agentoauthbinding': format_lazy(_('{} Agent OAuth binding'), _('View')),
    'terminal.add_agentoauthbinding': format_lazy(_('{} Agent OAuth binding'), _('Create')),
    'terminal.change_agentoauthbinding': format_lazy(_('{} Agent OAuth binding'), _('Update')),
    'terminal.delete_agentoauthbinding': format_lazy(_('{} Agent OAuth binding'), _('Delete')),
    'audits.integrationapplicationlog': _('Integration application log'),
    'audits.view_integrationapplicationlog': format_lazy(_('{} Integration application log'), _('View')),
    'audits.add_integrationapplicationlog': format_lazy(_('{} Integration application log'), _('Create')),
    'audits.change_integrationapplicationlog': format_lazy(_('{} Integration application log'), _('Update')),
    'audits.delete_integrationapplicationlog': format_lazy(_('{} Integration application log'), _('Delete')),
    'settings.leakpasswords': _('Leaked passwords'),
    'settings.view_leakpasswords': format_lazy(_('{} Leaked passwords'), _('View')),
    'settings.add_leakpasswords': format_lazy(_('{} Leaked passwords'), _('Create')),
    'settings.change_leakpasswords': format_lazy(_('{} Leaked passwords'), _('Update')),
    'settings.delete_leakpasswords': format_lazy(_('{} Leaked passwords'), _('Delete')),
    # Upgraded databases may still contain permissions for these removed models.
    'settings.chatprompt': _('Chat prompt'),
    'settings.view_chatprompt': format_lazy(_('{} Chat prompt'), _('View')),
    'settings.add_chatprompt': format_lazy(_('{} Chat prompt'), _('Create')),
    'settings.change_chatprompt': format_lazy(_('{} Chat prompt'), _('Update')),
    'settings.delete_chatprompt': format_lazy(_('{} Chat prompt'), _('Delete')),
    'chat_ai.conversation': _('Chat AI conversation'),
    'chat_ai.view_conversation': format_lazy(_('{} Chat AI conversation'), _('View')),
    'chat_ai.add_conversation': format_lazy(_('{} Chat AI conversation'), _('Create')),
    'chat_ai.change_conversation': format_lazy(_('{} Chat AI conversation'), _('Update')),
    'chat_ai.delete_conversation': format_lazy(_('{} Chat AI conversation'), _('Delete')),
    'chat_ai.agentrun': _('Chat AI agent run'),
    'chat_ai.view_agentrun': format_lazy(_('{} Chat AI agent run'), _('View')),
    'chat_ai.add_agentrun': format_lazy(_('{} Chat AI agent run'), _('Create')),
    'chat_ai.change_agentrun': format_lazy(_('{} Chat AI agent run'), _('Update')),
    'chat_ai.delete_agentrun': format_lazy(_('{} Chat AI agent run'), _('Delete')),
    'chat_ai.approval': _('Chat AI approval'),
    'chat_ai.view_approval': format_lazy(_('{} Chat AI approval'), _('View')),
    'chat_ai.add_approval': format_lazy(_('{} Chat AI approval'), _('Create')),
    'chat_ai.change_approval': format_lazy(_('{} Chat AI approval'), _('Update')),
    'chat_ai.delete_approval': format_lazy(_('{} Chat AI approval'), _('Delete')),
    'chat_ai.message': _('Chat AI message'),
    'chat_ai.view_message': format_lazy(_('{} Chat AI message'), _('View')),
    'chat_ai.add_message': format_lazy(_('{} Chat AI message'), _('Create')),
    'chat_ai.change_message': format_lazy(_('{} Chat AI message'), _('Update')),
    'chat_ai.delete_message': format_lazy(_('{} Chat AI message'), _('Delete')),
    'chat_ai.apicallaudit': _('Chat AI API call audit'),
    'chat_ai.view_apicallaudit': format_lazy(_('{} Chat AI API call audit'), _('View')),
    'chat_ai.add_apicallaudit': format_lazy(_('{} Chat AI API call audit'), _('Create')),
    'chat_ai.change_apicallaudit': format_lazy(_('{} Chat AI API call audit'), _('Update')),
    'chat_ai.delete_apicallaudit': format_lazy(_('{} Chat AI API call audit'), _('Delete')),
    'chat_ai.messagefile': _('Chat AI message file'),
    'chat_ai.view_messagefile': format_lazy(_('{} Chat AI message file'), _('View')),
    'chat_ai.add_messagefile': format_lazy(_('{} Chat AI message file'), _('Create')),
    'chat_ai.change_messagefile': format_lazy(_('{} Chat AI message file'), _('Update')),
    'chat_ai.delete_messagefile': format_lazy(_('{} Chat AI message file'), _('Delete')),
    'chat_ai.messageimage': _('Chat AI message image'),
    'chat_ai.view_messageimage': format_lazy(_('{} Chat AI message image'), _('View')),
    'chat_ai.add_messageimage': format_lazy(_('{} Chat AI message image'), _('Create')),
    'chat_ai.change_messageimage': format_lazy(_('{} Chat AI message image'), _('Update')),
    'chat_ai.delete_messageimage': format_lazy(_('{} Chat AI message image'), _('Delete')),
    'xpack.cloudaccount': _('Cloud account'),
    'orgs.organization': _("App organizations"),
    'tickets.comment': _("Ticket comment"),
    'tickets.view_ticket': _("Ticket"),
    'settings.setting': _("Common setting"),
    'rbac.view_permission': _('View permission tree'),
    'authentication.passkey': _("Passkey"),
    'oauth2_provider.accesstoken': _("Access token"),
    'oauth2_provider.view_accesstoken': _("View access token"),
    'oauth2_provider.delete_accesstoken': _("Revoke access token"),
}

xpack_nodes = [
    'xpack', 'tickets', 'gather_account_node',
    'audits.ticketaudit',
    'applications.remoteapp', "assets.accountbackupplan",
    "assets.accountbackupplanexecution",
    "rbac.orgrole", "rbac.orgrolebinding",
    'assets.gathereduser',
    'settings.change_interface', 'settings.change_sms',
    'users.invite_user', 'users.remove_user',
]


def _sort_action(node):
    if node.isParent:
        return ['zz', 0]

    report_permissions = list(THEME_PERMISSIONS.values())
    if node.title in report_permissions:
        return ['auditreport', report_permissions.index(node.title)]

    action_resource = node.title.split('.')[-1]
    action, resource = action_resource.split('_', 2)
    action_value_mapper = {
        'view': 2,
        'add': 4,
        'change': 6,
        'delete': 8
    }
    v = action_value_mapper.get(action, 10)
    return [resource, v]


def sort_nodes(node):
    value = []

    if node.isParent:
        value.append(50)
    else:
        value.append(0)

    value.extend(_sort_action(node))
    return value


class CounterTree(Tree):
    def get_total_count(self, node):
        count = getattr(node, '_total_count', None)
        if count is not None:
            return count

        if not node.data.isParent:
            return 1

        count = 0
        children = self.children(node.identifier)
        for child in children:
            if child.data.isParent:
                count += self.get_total_count(child)
            else:
                count += 1
        node._total_count = count
        return count

    def get_checked_count(self, node):
        count = getattr(node, '_checked_count', None)
        if count is not None:
            return count

        if not node.data.isParent:
            if node.data.checked:
                return 1
            else:
                return 0

        count = 0
        children = self.children(node.identifier)
        for child in children:
            if child.data.isParent:
                count += self.get_checked_count(child)
            else:
                if child.data.checked:
                    count += 1
        node._checked_count = count
        return count

    def add_nodes_to_tree(self, ztree_nodes):
        pending = ztree_nodes
        while pending:
            failed = []
            for node in pending:
                try:
                    self.create_node(node.name, node.id, node.pId, data=node)
                except NodeIDAbsentError:
                    failed.append(node)
            if len(failed) == len(pending):
                # Reparent the missing ancestor (or break one cycle), keeping
                # descendants attached and the serialized pId in sync.
                pending_ids = {node.id for node in failed}
                node = next((node for node in failed if node.pId not in pending_ids), failed[0])
                node.pId = self.root
                self.create_node(node.name, node.id, node.pId, data=node)
                failed.remove(node)
            pending = failed


class PermissionTreeUtil:
    get_permissions: Callable
    action_mapper = {
        'add': _('Create'),
        'view': _('View'),
        'change': _('Update'),
        'delete': _('Delete')
    }
    action_icon = {
        'add': 'add',
        'view': 'view',
        'change': 'change',
        'delete': 'delete',
        'invite': 'invite',
        'match': 'match',
        'remove': 'remove'
    }

    def __init__(self, permissions, scope, check_disabled=False):
        self.permissions = self.prefetch_permissions(permissions)
        self.all_permissions = self.prefetch_permissions(
            Permission.get_permissions(scope)
        )
        self.check_disabled = check_disabled
        self.lang = get_language()

    @staticmethod
    def prefetch_permissions(perms):
        return perms.select_related('content_type') \
            .annotate(app=F('content_type__app_label')) \
            .annotate(model=F('content_type__model'))

    def create_apps_nodes(self):
        all_apps = apps.get_app_configs()
        apps_name_mapper = {
            app.name: app.verbose_name
            for app in all_apps if hasattr(app, 'verbose_name')
        }
        nodes = []

        for i in app_nodes_data:
            app = i['id']
            name = i.get('name') or apps_name_mapper.get(app, app)
            view = i.get('view', 'other')

            app_data = {
                'id': app,
                'name': name,
                'pId': view,
            }
            node = self._create_node(app_data, 'app', is_open=False)
            nodes.append(node)
        return nodes

    @staticmethod
    def _check_model_xpack(model_id):
        app, model = model_id.split('.', 2)
        if settings.XPACK_ENABLED:
            return True
        if app in xpack_nodes:
            return False
        if model_id in xpack_nodes:
            return False
        return True

    def _create_models_nodes(self):
        content_types = ContentType.objects.all()

        nodes = {}
        for ct in content_types:
            model_id = '{}.{}'.format(ct.app_label, ct.model)
            model_id = model_id_aliases.get(model_id, model_id)
            if not self._check_model_xpack(model_id):
                continue

            # 获取 pid
            app = ct.app_label
            if model_id in special_pid_mapper:
                app = special_pid_mapper[model_id]

            # 获取 name
            name = f'{ct.name}'
            if model_id in verbose_name_mapper:
                name = verbose_name_mapper[model_id]

            node = self._create_node({
                'id': model_id,
                'name': name,
                'pId': app,
            }, 'model', is_open=False)
            nodes[model_id] = node
        return list(nodes.values())

    def _get_permission_name_icon(self, p: Permission, content_types_name_mapper: dict):
        action, resource = p.codename.split('_', 1)
        icon = self.action_icon.get(action, 'file')
        name = verbose_name_mapper.get(p.app_label_codename)
        if name:
            return name, icon

        app_model = '%s.%s' % (p.content_type.app_label, resource)
        if self.lang == 'en':
            name = p.name
        # 因为默认的权限位是没有翻译的，所以我们要用 action + resource name 去拼
        elif action in self.action_mapper and app_model in content_types_name_mapper:
            action_name = self.action_mapper[action]
            resource_name = content_types_name_mapper[app_model]
            sep = ''
            name = '{}{}{}'.format(action_name, sep, resource_name)
        # 手动创建的 permission
        else:
            name = gettext(p.name)
        name = name.replace('Can ', '').replace('可以', '').capitalize()
        return name, icon

    def _create_perms_nodes(self):
        permissions_id = set(self.permissions.values_list('id', flat=True))
        nodes = {}
        content_types = ContentType.objects.all()
        content_types_name_mapper = {ct.app_model: ct.name for ct in content_types}

        for p in self.all_permissions:
            model_id = f'{p.app}.{p.model}'
            canonical_model_id = model_id_aliases.get(model_id, model_id)
            if (
                model_id == 'rbac.menupermission'
                and p.codename in LEGACY_REPORT_PERMISSION_CODENAMES
            ):
                continue
            if not self._check_model_xpack(model_id):
                continue
            title = p.app_label_codename
            if not settings.XPACK_ENABLED and title in xpack_nodes:
                continue

            # name 要特殊处理，解决 i18n 问题
            name, icon = self._get_permission_name_icon(p, content_types_name_mapper)
            if settings.DEBUG_DEV:
                name += '[{}]'.format(p.app_label_codename)

            pid = canonical_model_id
            # perm node 的特殊设置用的是 title，因为 id 是数字，不一致
            if title in special_pid_mapper:
                pid = special_pid_mapper[title]

            checked = p.id in permissions_id
            key = title if canonical_model_id in model_id_aliases.values() else p.id
            existing = nodes.get(key)
            if existing:
                checked = checked or existing.checked
                if model_id != canonical_model_id:
                    existing.checked = checked
                    continue

            node = TreeNode(**{
                'id': p.id,
                'name': name,
                'title': title,
                'pId': pid,
                'isParent': False,
                'chkDisabled': self.check_disabled,
                'iconSkin': icon,
                'checked': checked,
                'open': False,
                'meta': {
                    'type': 'perm',
                }
            })
            nodes[key] = node
        return list(nodes.values())

    def _create_node(self, data, tp, is_parent=True, is_open=True, icon='', checked=None):
        assert data.get('id')
        assert data.get('name')
        assert data.get('pId') is not None

        node_data = {
            'isParent': is_parent,
            'iconSkin': icon,
            'open': is_open,
            'chkDisabled': self.check_disabled,
            'checked': checked,
            'meta': {
                'type': tp,
            },
            **data
        }
        node_data['title'] = node_data['id']
        node = TreeNode(**node_data)
        if settings.DEBUG_DEV:
            node.name += ('[' + node.id + ']')
        return node

    def _create_root_tree_node(self):
        node = self._create_node(root_node_data, 'root')
        return node

    def _create_views_node(self):
        nodes = []
        for view_data in view_nodes_data:
            data = {
                **view_data,
                'pId': '$ROOT$',
            }
            node = self._create_node(data, 'view', is_open=True)
            nodes.append(node)
        return nodes

    def _create_extra_nodes(self):
        nodes = []
        for data in extra_nodes_data:
            node = self._create_node(data, 'extra', is_open=False)
            nodes.append(node)
        return nodes

    @staticmethod
    def compute_nodes_count(ztree_nodes):
        tree = CounterTree()
        reverse_nodes = ztree_nodes[::-1]
        root = reverse_nodes[0]
        tree.create_node(root.name, root.id, data=root)
        tree.add_nodes_to_tree(reverse_nodes[1:])
        counter_nodes = tree.all_nodes()

        node_counts = {}
        for n in counter_nodes:
            if not n:
                continue
            total_count = tree.get_total_count(n)
            checked_count = tree.get_checked_count(n)
            node_counts[n.identifier] = [checked_count, total_count]

        nodes = []
        for node in ztree_nodes:
            counter = node_counts[node.id]
            if not counter:
                counter = [0, 0]
            checked_count, total_count = counter
            if total_count == 0:
                continue
            if node.isParent:
                node.name += ' ({}/{})'.format(checked_count, total_count)
            if checked_count != 0:
                node.checked = True
            nodes.append(node)
        return nodes

    def create_tree_nodes(self):
        nodes = self._create_perms_nodes()
        nodes += self._create_models_nodes()
        nodes += self.create_apps_nodes()
        nodes += self._create_extra_nodes()
        nodes += self._create_views_node()
        nodes += [self._create_root_tree_node()]

        nodes = self.compute_nodes_count(nodes)
        nodes.sort(key=sort_nodes)
        return nodes
