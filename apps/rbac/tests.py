from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from django.db import models
from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import Signal
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils.translation import override

from common.const.signals import OP_LOG_SKIP_SIGNAL
from rbac.builtin import BuiltinRole
from rbac.const import COMPONENT_PERMISSIONS, Scope
from rbac.models import (
    OrgRole, OrgRoleBinding, Permission, Role,
    RoleBinding, SystemRole, SystemRoleBinding,
)

# Create your tests here.

# TODO: Model
# 用户             User
# 角色             Role
# 权限             Permission
# 用户-角色 关系    RoleBinding
# 角色-权限 关系    Role


# TODO:
#  1. 创建用户、邀请用户 (给用户添加角色)
#  2. 创建角色 (创建角色并指定权限集)
#  3. APIView 控制用户访问权限 (获取用户访问API行为的codename，获取用户角色-权限，判断是否包含)
#  4. 获取权限集 (分类获取 scope: system、org、app)
#  5. 定义权限位 (整理所有权限位并分类，同时在Model中重新定义权限名称)
#  7. 添加内置角色
#  6. 修改用户Model/Serializer/API，删除旧role字段，关联新role
#  8. 权限位名称翻译 (整理一个dict，key为codename，value为翻译)
#  9. 修改用户-组织关联的角色，修改表结构
#  10. 前端获取所有权限，给每个按钮添加对应的权限控制指令


@override_settings(DEBUG_DEV=False)
class PermissionTreeTranslationTests(TestCase):
    def test_chinese_permission_labels(self):
        with override('zh-hans'):
            nodes = Permission.create_tree_nodes(Permission.objects.none(), 'system')
            by_title = {node.title: node for node in nodes}
            self.assertEqual(by_title['rbac.view_usercredential'].name, '查看用户凭据')
            self.assertEqual(by_title['terminal.agentsession'].name, 'Agent 会话 (0/4)')
            self.assertEqual(by_title['audits.integrationapplicationlog'].name, '集成应用日志 (0/4)')
            self.assertEqual(by_title['audits.add_integrationapplicationlog'].name, '创建集成应用日志')


class BuiltinRolePermissionTests(TestCase):
    def test_component_permissions_are_exact_and_complete(self) -> None:
        from django.contrib.contenttypes.models import ContentType
        from terminal.models import Session

        Permission.objects.create(
            content_type=ContentType.objects.get_for_model(Session),
            codename='preview_session', name='Unrelated permission with a matching suffix',
        )
        role = BuiltinRole.system_component
        permissions = Permission.objects.filter(id__in=role.default_perms)
        self.assertEqual(set(Permission.to_perms(permissions)), COMPONENT_PERMISSIONS)
        self.assertTrue({
            'authentication.add_superconnectiontoken', 'authentication.view_superconnectiontoken',
            'authentication.view_superconnectiontokensecret', 'terminal.view_terminalconfig',
            'terminal.add_status', 'terminal.add_session', 'terminal.change_session',
            'terminal.upload_sessionreplay', 'terminal.add_command', 'terminal.view_applet',
            'terminal.view_appprovider', 'tickets.add_superticket', 'perms.view_userassets',
        } <= COMPONENT_PERMISSIONS)
        self.assertTrue({
            'orgs.add_organization', 'orgs.change_organization', 'orgs.delete_organization',
            'users.change_user', 'accounts.view_accountsecret', 'assets.view_asset',
            'rbac.add_rolebinding', 'settings.change_setting', 'terminal.delete_session',
        }.isdisjoint(COMPONENT_PERMISSIONS))

    def test_component_registration_skips_default_membership(self) -> None:
        from orgs.models import Organization
        from terminal.const import TerminalType
        from terminal.models import CommandStorage, ReplayStorage
        from terminal.serializers import TerminalRegistrationSerializer

        for storage in (CommandStorage, ReplayStorage):
            storage.objects.get_or_create(name='default', defaults={'type': 'server'})
        for kind in TerminalType.values:
            with self.subTest(kind=kind):
                serializer = TerminalRegistrationSerializer(data={'name': f'review-{kind}', 'type': kind})
                serializer.is_valid(raise_exception=True)
                with self.captureOnCommitCallbacks(execute=True):
                    user = serializer.save().user
                Organization.default().add_member(user)
                binding = RoleBinding.objects_raw.get(user=user)
                self.assertEqual(str(binding.role_id), BuiltinRole.system_component.id)
                self.assertEqual(binding.scope, Scope.system)
                self.assertIsNone(binding.org_id)
                self.assertFalse(user.groups.exists())
                self.assertEqual(set(user.get_all_permissions()), COMPONENT_PERMISSIONS)

    def test_signed_component_requests_allow_heartbeat_but_deny_management(self) -> None:
        from django.utils.http import http_date
        from httpsig.requests_auth import HTTPSignatureAuth
        from requests import Request
        from rest_framework.test import APIClient
        from terminal.models import CommandStorage, ReplayStorage
        from terminal.serializers import TerminalRegistrationSerializer

        for storage in (CommandStorage, ReplayStorage):
            storage.objects.get_or_create(name='default', defaults={'type': 'server'})
        client = APIClient()
        for kind in ('koko', 'magnus'):
            serializer = TerminalRegistrationSerializer(data={'name': f'signed-{kind}', 'type': kind})
            serializer.is_valid(raise_exception=True)
            key = serializer.save().user.access_key
            auth = HTTPSignatureAuth(
                key_id=str(key.id), secret=str(key.secret), algorithm='hmac-sha256',
                headers=['(request-target)', 'date'],
            )
            for method, path, expected in (
                ('GET', 'terminal/terminals/config/', 200),
                ('POST', 'terminal/terminals/status/', 201),
                ('POST', 'users/users/', 403),
                ('GET', 'assets/assets/', 403),
                ('GET', 'rbac/roles/', 403),
                ('GET', 'audits/operate-logs/', 403),
            ):
                with self.subTest(kind=kind, path=path):
                    url = '/api/v1/' + path
                    request = Request(method, 'http://testserver' + url, auth=auth, headers={'Date': http_date()})
                    headers = request.prepare().headers
                    response = client.generic(
                        method, url, '{"sessions":[]}' if method == 'POST' else '',
                        content_type='application/json', HTTP_X_JMS_ORG='ROOT',
                        HTTP_DATE=headers['Date'], HTTP_AUTHORIZATION=headers['Authorization'],
                    )
                    self.assertEqual(response.status_code, expected)

    def test_upgrade_consolidates_only_component_bindings_and_preserves_keys(self) -> None:
        from orgs.models import Organization
        from django.apps import apps
        from rbac.signal_handlers import after_migrate_update_builtin_role_permissions
        from users.models import User

        org = Organization.default()
        common = BuiltinRole.system_component.get_role()
        legacy = [
            Role.objects.get_or_create(
                pk=UUID(int=index), defaults={'name': name, 'scope': Scope.system, 'builtin': True},
            )[0]
            for index, name in ((8, 'KaelComponent'), (9, 'TinkerComponent'))
        ]
        human = User.objects.create(username='reader', name='reader', email='reader@example.org')
        org.add_member(human)
        user, key = User.create_service_account('component', 'component@local.domain', '')
        other, _ = User.create_service_account('other', 'other@local.domain', '')
        orphan, _ = User.create_service_account('orphan', 'orphan@local.domain', '')
        for member in (user, other, orphan):
            RoleBinding.objects_raw.create(user=member, org=org, role=common)
        original = RoleBinding.objects_raw.create(user=user, role=common)
        RoleBinding.objects_raw.create(user=user, role=legacy[0])
        RoleBinding.objects_raw.create(user=other, role=legacy[1])
        common.permissions.add(Permission.objects.get(
            content_type__app_label='assets', codename='delete_asset',
        ))
        last = list(apps.get_app_configs())[-1]
        for _ in range(2):
            after_migrate_update_builtin_role_permissions(last, last)
            self.assertEqual(set(Permission.to_perms(common.permissions.all())), COMPONENT_PERMISSIONS)
            self.assertEqual(RoleBinding.objects_raw.get(user=user).pk, original.pk)
            self.assertEqual(RoleBinding.objects_raw.get(user=other).role, common)
            self.assertFalse(RoleBinding.objects_raw.filter(user=orphan).exists())
            self.assertTrue(org.members.filter(pk=human.pk).exists())
            self.assertEqual(user.access_key.pk, key.pk)

    @override_settings(XPACK_LICENSE_IS_VALID=False)
    def test_stale_cache_and_extra_grants_cannot_expand_component_access(self) -> None:
        from users.models import User

        user, _ = User.create_service_account('component', 'component@local.domain', '')
        user.system_roles.add_role_system_component()
        user.system_roles.add_role_system_admin()
        user = User.objects.get(pk=user.pk)
        self.assertFalse(user.is_superuser)
        self.assertEqual(set(user.get_all_permissions()), COMPONENT_PERMISSIONS)
        with patch('users.models.user._role.cache') as cache:
            cache.get.return_value = {
                'licensed': False, 'perms': ['terminal.add_status', 'assets.delete_asset'],
            }
            self.assertTrue(user.has_perm('terminal.add_status'))
            self.assertFalse(user.has_perm('assets.delete_asset'))


class RoleCacheInvalidationSignalTests(SimpleTestCase):
    role_senders = (Role, SystemRole, OrgRole)
    role_binding_senders = (RoleBinding, SystemRoleBinding, OrgRoleBinding)
    pre_actions = ('pre_add', 'pre_remove', 'pre_clear')
    post_actions = ('post_add', 'post_remove', 'post_clear')

    @staticmethod
    def _send_model_signal(
        signal: Signal,
        sender: type[models.Model],
        instance: models.Model,
    ) -> None:
        kwargs = {'created': False} if signal is post_save else {}
        signal.send(sender=sender, instance=instance, **kwargs)

    @staticmethod
    def _send_role_permissions_m2m_signal(
        action: str,
        *,
        instance: models.Model | None = None,
        reverse: bool = False,
        pk_set: set[Any] | None = None,
    ) -> None:
        target = instance if instance is not None else Role()
        setattr(target, OP_LOG_SKIP_SIGNAL, True)
        m2m_changed.send(
            sender=Role.permissions.through,
            instance=target,
            action=action,
            reverse=reverse,
            model=Role if reverse else Permission,
            pk_set=pk_set,
        )

    @patch('rbac.signal_handlers._invalidate_role_bound_users_cache')
    def test_role_changes_invalidate_bound_users_cache(
        self, invalidate_bound_users: MagicMock
    ) -> None:
        for sender in self.role_senders:
            for signal, signal_name in (
                (post_save, 'post_save'), (post_delete, 'post_delete')
            ):
                with self.subTest(sender=sender.__name__, signal=signal_name):
                    invalidate_bound_users.reset_mock()
                    role = sender()
                    self._send_model_signal(signal, sender, role)
                    invalidate_bound_users.assert_called_once_with([role.pk])

    @patch('rbac.signal_handlers.invalidate_users_rbac_perms_cache')
    def test_role_binding_changes_invalidate_bound_user_cache(
        self, invalidate_users: MagicMock
    ) -> None:
        for sender in self.role_binding_senders:
            for signal, signal_name in (
                (post_save, 'post_save'), (post_delete, 'post_delete')
            ):
                with self.subTest(sender=sender.__name__, signal=signal_name):
                    invalidate_users.reset_mock()
                    user_id = uuid4()
                    binding = sender(user_id=user_id)
                    self._send_model_signal(signal, sender, binding)
                    invalidate_users.assert_called_once_with([user_id])

    @patch('rbac.signal_handlers.invalidate_all_rbac_perms_cache')
    @patch('rbac.signal_handlers._invalidate_role_bound_users_cache')
    def test_role_permissions_m2m_pre_actions_do_not_expire_cache(
        self,
        invalidate_bound_users: MagicMock,
        invalidate_all: MagicMock,
    ) -> None:
        for action in self.pre_actions:
            with self.subTest(action=action):
                invalidate_bound_users.reset_mock()
                invalidate_all.reset_mock()
                self._send_role_permissions_m2m_signal(
                    action, pk_set={uuid4()} if action != 'pre_clear' else None,
                )
                invalidate_bound_users.assert_not_called()
                invalidate_all.assert_not_called()

    @patch('rbac.signal_handlers._invalidate_role_bound_users_cache')
    def test_role_permissions_m2m_post_actions_invalidate_bound_users_once(
        self, invalidate_bound_users: MagicMock
    ) -> None:
        for action in self.post_actions:
            with self.subTest(action=action):
                invalidate_bound_users.reset_mock()
                role = Role()
                pk_set = None if action == 'post_clear' else {uuid4()}
                self._send_role_permissions_m2m_signal(
                    action, instance=role, pk_set=pk_set,
                )
                invalidate_bound_users.assert_called_once_with((role.pk,))

    @patch('rbac.signal_handlers.transaction.on_commit')
    @patch('rbac.signal_handlers.transaction.get_connection')
    @patch('users.models.User.expire_users_rbac_perms_cache')
    def test_reverse_permission_clear_expires_cache_again_after_commit(
        self,
        expire_all: MagicMock,
        get_connection: MagicMock,
        on_commit: MagicMock,
    ) -> None:
        connection = MagicMock()
        connection.in_atomic_block = True
        get_connection.return_value = connection

        self._send_role_permissions_m2m_signal(
            'post_clear', instance=Permission(), reverse=True, pk_set=None,
        )

        expire_all.assert_called_once_with()
        on_commit.assert_called_once()
        on_commit.call_args.args[0]()
        self.assertEqual(expire_all.call_count, 2)

    @patch('rbac.signal_handlers.transaction.on_commit')
    @patch('rbac.signal_handlers.transaction.get_connection')
    @patch('users.models.User.expire_users_rbac_perms_cache_by_ids')
    def test_binding_changes_expire_cache_again_after_transaction_commit(
        self,
        expire_users: MagicMock,
        get_connection: MagicMock,
        on_commit: MagicMock,
    ) -> None:
        connection = MagicMock()
        connection.in_atomic_block = True
        get_connection.return_value = connection

        user_id = uuid4()
        self._send_model_signal(
            post_save, RoleBinding, RoleBinding(user_id=user_id),
        )

        expire_users.assert_called_once_with(frozenset({user_id}))
        on_commit.assert_called_once()
        on_commit.call_args.args[0]()
        self.assertEqual(expire_users.call_count, 2)
        self.assertEqual(
            expire_users.call_args_list[1].args,
            (frozenset({user_id}),),
        )

    @patch('rbac.signal_handlers.transaction.on_commit')
    @patch('rbac.signal_handlers.transaction.get_connection')
    @patch('users.models.User.expire_users_rbac_perms_cache_by_ids')
    def test_binding_changes_outside_transaction_do_not_register_on_commit(
        self,
        expire_users: MagicMock,
        get_connection: MagicMock,
        on_commit: MagicMock,
    ) -> None:
        connection = MagicMock()
        connection.in_atomic_block = False
        get_connection.return_value = connection

        user_id = uuid4()
        self._send_model_signal(
            post_save, RoleBinding, RoleBinding(user_id=user_id),
        )

        expire_users.assert_called_once_with(frozenset({user_id}))
        on_commit.assert_not_called()
