from unittest.mock import MagicMock, patch

from django.db import models
from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import Signal
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils.translation import override

from common.const.signals import OP_LOG_SKIP_SIGNAL
from rbac.models import (
    OrgRole, OrgRoleBinding, Permission, Role,
    RoleBinding, SystemRole, SystemRoleBinding,
)
from rbac.signal_handlers import expire_rbac_perms_cache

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


class RoleCacheInvalidationSignalTests(SimpleTestCase):
    role_senders = (Role, SystemRole, OrgRole)
    role_binding_senders = (RoleBinding, SystemRoleBinding, OrgRoleBinding)
    pre_actions = ('pre_add', 'pre_remove', 'pre_clear')
    post_actions = ('post_add', 'post_remove', 'post_clear')

    @staticmethod
    def _send_model_signal(signal: Signal, sender: type[models.Model]) -> None:
        kwargs = {'created': False} if signal is post_save else {}
        signal.send(sender=sender, instance=sender(), **kwargs)

    @staticmethod
    def _send_role_permissions_m2m_signal(action: str) -> None:
        instance = Role()
        setattr(instance, OP_LOG_SKIP_SIGNAL, True)
        m2m_changed.send(
            sender=Role.permissions.through,
            instance=instance,
            action=action,
            reverse=False,
            model=Permission,
            pk_set=set(),
        )

    def _assert_model_signals_expire_cache(
        self, senders: tuple[type[models.Model], ...], expire_cache: MagicMock
    ) -> None:
        for sender in senders:
            for signal, signal_name in (
                (post_save, 'post_save'), (post_delete, 'post_delete')
            ):
                with self.subTest(sender=sender.__name__, signal=signal_name):
                    expire_cache.reset_mock()
                    self._send_model_signal(signal, sender)
                    expire_cache.assert_called_once_with()

    @patch('users.models.User.expire_users_rbac_perms_cache')
    def test_role_changes_expire_permission_cache(
        self, expire_cache: MagicMock
    ) -> None:
        self._assert_model_signals_expire_cache(self.role_senders, expire_cache)

    @patch('users.models.User.expire_users_rbac_perms_cache')
    def test_role_binding_changes_expire_permission_cache(
        self, expire_cache: MagicMock
    ) -> None:
        self._assert_model_signals_expire_cache(
            self.role_binding_senders, expire_cache
        )

    @patch('users.models.User.expire_users_rbac_perms_cache')
    def test_role_permissions_m2m_pre_actions_do_not_expire_cache(
        self, expire_cache: MagicMock
    ) -> None:
        for action in self.pre_actions:
            with self.subTest(action=action):
                expire_cache.reset_mock()
                self._send_role_permissions_m2m_signal(action)
                expire_cache.assert_not_called()

    @patch('users.models.User.expire_users_rbac_perms_cache')
    def test_role_permissions_m2m_post_actions_expire_cache_once(
        self, expire_cache: MagicMock
    ) -> None:
        for action in self.post_actions:
            with self.subTest(action=action):
                expire_cache.reset_mock()
                self._send_role_permissions_m2m_signal(action)
                expire_cache.assert_called_once_with()

    @patch('rbac.signal_handlers.transaction.on_commit')
    @patch('rbac.signal_handlers.transaction.get_connection')
    @patch('users.models.User.expire_users_rbac_perms_cache')
    def test_role_changes_expire_cache_again_after_transaction_commit(
        self,
        expire_cache: MagicMock,
        get_connection: MagicMock,
        on_commit: MagicMock,
    ) -> None:
        connection = MagicMock()
        connection.in_atomic_block = True
        get_connection.return_value = connection
        self._send_model_signal(post_save, Role)
        expire_cache.assert_called_once_with()
        on_commit.assert_called_once_with(expire_rbac_perms_cache)
        on_commit.call_args.args[0]()
        self.assertEqual(expire_cache.call_count, 2)
