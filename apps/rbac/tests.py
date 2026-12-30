from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.db import models
from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import Signal
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils.translation import override

from common.const.signals import OP_LOG_SKIP_SIGNAL
from rbac.builtin import BuiltinRole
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
    def test_system_component_excludes_organization_write_permissions(self):
        permissions = Permission.objects.filter(
            id__in=BuiltinRole.system_component.default_perms
        )
        perms = set(Permission.to_perms(permissions))
        self.assertNotIn('orgs.add_organization', perms)
        self.assertNotIn('orgs.change_organization', perms)
        self.assertNotIn('orgs.delete_organization', perms)
        self.assertIn('orgs.view_organization', perms)

    def test_kael_component_has_minimal_whitelist_permissions(self):
        permissions = Permission.objects.filter(
            id__in=BuiltinRole.kael_component.default_perms
        )
        perms = set(Permission.to_perms(permissions))
        self.assertEqual(perms, {
            'terminal.view_terminalconfig',
            'terminal.add_status',
        })

    def test_tinker_component_has_minimal_whitelist_permissions(self):
        permissions = Permission.objects.filter(
            id__in=BuiltinRole.tinker_component.default_perms
        )
        perms = set(Permission.to_perms(permissions))
        self.assertEqual(perms, {
            'terminal.view_terminalconfig',
            'terminal.add_status',
            'terminal.view_applet',
            'authentication.view_superconnectiontokensecret',
        })
        self.assertNotIn('users.view_user', perms)
        self.assertNotIn('authentication.add_superconnectiontoken', perms)
        self.assertNotIn('assets.view_asset', perms)

    def test_add_role_for_terminal_type_assigns_least_privilege_role(self):
        from users.models import User

        BuiltinRole.sync_to_db()
        for terminal_type, expected_role in (
            ('kael', BuiltinRole.kael_component),
            ('tinker', BuiltinRole.tinker_component),
            ('koko', BuiltinRole.system_component),
        ):
            with self.subTest(terminal_type=terminal_type):
                sa, _ = User.create_service_account(
                    f'test-sa-{terminal_type}',
                    f'test-sa-{terminal_type}@local.domain',
                    '',
                )
                sa.system_roles.add_role_for_terminal_type(terminal_type)
                self.assertEqual(
                    {str(uid) for uid in sa.system_roles.values_list('id', flat=True)},
                    {expected_role.id},
                )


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
