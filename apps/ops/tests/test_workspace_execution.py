from contextlib import redirect_stdout
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from acls.models.login_asset_acl import LoginAssetPolicy
from assets.models import Asset, Node, PlatformAutomation
from ops.const import Types
from workspaces.const import WORKSPACE_ALL_ACCOUNTS, WorkspaceAssetAction, WorkspaceType
from accounts.models import Account
from ops.ansible import JMSInventory
from ops.models import JobTemplate, JobExecution
from workspaces.models import Workspace, WorkspaceAssetGrant
from workspaces.tests.test_asset import WorkspaceAssetTestCase
from ops.workspace_inventory import WorkspaceInventory
from workspaces.asset_pool import get_workspace_asset_accounts
from users.models import User

POOL_ERROR = 'The asset is not in the workspace asset pool, or the pool does not allow this action'


class WorkspaceExecutionTestCase(WorkspaceAssetTestCase):
    def setUp(self) -> None:
        super().setUp()
        PlatformAutomation.objects.update_or_create(platform=self.platform, defaults={'ansible_enabled': True})
        self.platform.refresh_from_db()
        self.enterContext(redirect_stdout(StringIO()))

    def grant(self, asset: Asset | None = None, node: Node | None = None, accounts: list[str] | None = None,
              actions: int = WorkspaceAssetAction.execute, **kwargs) -> WorkspaceAssetGrant:
        return WorkspaceAssetGrant.objects.create(
            workspace=self.team, asset=asset, node=node, accounts=accounts or ['ops'], actions=actions, **kwargs,
        )

    def make_job(self, assets: list[Asset], creator: User | None = None, team: bool = True, **kwargs) -> JobTemplate:
        data = {
            'name': None, 'instant': True, 'type': Types.adhoc, 'module': 'shell', 'args': 'uptime',
            'runas': 'ops', 'runas_policy': 'skip', 'creator': creator or self.bob,
            'workspace': self.team if team else None,
        }
        data.update(kwargs)
        job = JobTemplate.objects.create(**data)
        job.assets.set(assets)
        return job

    def generate(self, inventory: JMSInventory) -> dict:
        return inventory.generate('/tmp')['all']['hosts']


class WorkspaceInventoryTests(WorkspaceExecutionTestCase):
    def test_assets_outside_the_pool_are_excluded_with_reason(self) -> None:
        self.grant(self.web)
        job = self.make_job([self.web, self.secret])

        inventory = job.inventory_builder
        self.assertIsInstance(inventory, WorkspaceInventory)
        hosts = self.generate(inventory)
        self.assertEqual(set(hosts), {'pool-web'})
        self.assertEqual(hosts['pool-web']['ansible_user'], 'ops')
        self.assertEqual(inventory.exclude_hosts, {'pool-secret': POOL_ERROR})

    def test_pool_does_not_depend_on_the_runner_permissions(self) -> None:
        # Carol has no asset permission at all; the pool alone authorizes the job.
        self.grant(self.secret)
        job = self.make_job([self.secret], creator=self.carol)
        self.assertEqual(set(self.generate(job.inventory_builder)), {'pool-secret'})

    def test_node_grant_covers_assets_under_the_node(self) -> None:
        node = Node.org_root().create_child('pool-node')
        node.assets.add(self.db)
        self.grant(node=node)

        self.assertEqual(get_workspace_asset_accounts(self.team, WorkspaceAssetAction.execute), {self.db.id: {'ops'}})
        job = self.make_job([self.db, self.web])
        self.assertEqual(set(self.generate(job.inventory_builder)), {'pool-db'})

    def test_job_nodes_are_expanded_and_filtered_by_the_pool(self) -> None:
        node = Node.org_root().create_child('job-node')
        node.assets.add(self.web, self.secret)
        self.grant(self.web)
        job = self.make_job([])
        job.nodes.set([node])

        inventory = job.inventory_builder
        self.assertEqual(set(self.generate(inventory)), {'pool-web'})
        self.assertEqual(inventory.exclude_hosts, {'pool-secret': POOL_ERROR})

    def test_only_granted_accounts_can_be_used(self) -> None:
        self.grant(self.web, accounts=['ops'])
        job = self.make_job([self.web], runas='root')

        inventory = job.inventory_builder
        self.assertEqual({a.username for a in inventory.get_asset_sorted_accounts(self.web)}, {'ops'})
        self.assertEqual(self.generate(inventory), {})
        self.assertIn('pool-web', inventory.exclude_hosts)

    def test_all_accounts_grant_allows_every_active_account(self) -> None:
        self.grant(self.web, accounts=[WORKSPACE_ALL_ACCOUNTS])
        Account.objects.filter(asset=self.web, username='ops').update(is_active=False)
        job = self.make_job([self.web], runas='root')

        inventory = job.inventory_builder
        self.assertEqual({a.username for a in inventory.get_asset_sorted_accounts(self.web)}, {'root'})
        self.assertEqual(self.generate(inventory)['pool-web']['ansible_user'], 'root')

    def test_upload_needs_an_upload_grant(self) -> None:
        self.grant(self.web, actions=WorkspaceAssetAction.execute)
        self.grant(self.db, actions=WorkspaceAssetAction.all())
        job = self.make_job([self.web, self.db], type=Types.upload_file, args='')

        inventory = job.inventory_builder
        self.assertEqual(set(self.generate(inventory)), {'pool-db'})
        self.assertEqual(inventory.exclude_hosts, {'pool-web': POOL_ERROR})

    def test_execute_needs_an_execute_grant(self) -> None:
        self.grant(self.web, actions=WorkspaceAssetAction.upload)
        job = self.make_job([self.web])
        self.assertEqual(self.generate(job.inventory_builder), {})

    def test_expired_and_inactive_grants_are_ignored(self) -> None:
        self.grant(self.web, date_expired=timezone.now() - timedelta(minutes=1))
        self.grant(self.db, is_active=False)
        job = self.make_job([self.web, self.db])
        self.assertEqual(self.generate(job.inventory_builder), {})

    def test_inactive_workspace_has_an_empty_pool(self) -> None:
        self.grant(self.web)
        self.team.is_active = False
        self.team.save()
        job = self.make_job([self.web])
        self.assertIsInstance(job.inventory_builder, WorkspaceInventory)
        self.assertEqual(self.generate(job.inventory_builder), {})

    def test_personal_and_workspaceless_jobs_keep_user_permissions(self) -> None:
        self.grant(self.web)
        personal = Workspace.objects.get_or_create_personal(self.carol)
        for workspace in (personal, None):
            with self.subTest(workspace=workspace):
                job = self.make_job([self.web], creator=self.carol, workspace=workspace)
                inventory = job.inventory_builder
                self.assertNotIsInstance(inventory, WorkspaceInventory)
                # Carol has no asset permission, so nothing is runnable.
                self.assertEqual(self.generate(inventory), {})

    def test_workspace_from_another_org_is_ignored(self) -> None:
        other = Workspace.objects.create(name='Other', type=WorkspaceType.team, org_id=self.other_org.id)
        job = self.make_job([self.web], creator=self.carol, workspace=other)
        self.assertIsNone(job.team_workspace)
        self.assertNotIsInstance(job.inventory_builder, WorkspaceInventory)


class WorkspaceExecutionChecksTests(WorkspaceExecutionTestCase):
    def test_team_jobs_skip_user_permission_and_acl_checks(self) -> None:
        self.grant(self.secret)
        execution = self.make_job([self.secret], creator=self.carol).create_execution()

        with patch('ops.models.job.UserPermAssetUtil') as perm_util, \
                patch('ops.models.job.DataMaskingRule.filter_queryset') as masking, \
                patch('ops.models.job.CommandFilterACL.filter_queryset') as command_acl, \
                patch('ops.models.job.match_rejected_login_asset_acl') as login_acl:
            execution.before_start()
            execution.check_login_asset_acls('127.0.0.1')

        perm_util.assert_not_called()
        masking.assert_not_called()
        command_acl.assert_not_called()
        login_acl.assert_not_called()

    @override_settings(SECURITY_COMMAND_BLACKLIST=['reboot'])
    def test_team_jobs_keep_the_global_command_blacklist(self) -> None:
        self.grant(self.web)
        execution = self.make_job([self.web], args='reboot now').create_execution()
        with patch('ops.models.job.CommandExecutionAlert'), self.assertRaises(Exception):
            execution.before_start()

    def test_team_playbooks_keep_the_dangerous_keyword_check(self) -> None:
        self.grant(self.web)
        with patch.object(JobTemplate, 'project') as playbook:
            playbook.check_dangerous_keywords.return_value = [{'line': 1, 'file': 'main.yml', 'keyword': 'shell'}]
            execution = self.make_job([self.web], type=Types.playbook, args='').create_execution()
            with self.assertRaisesMessage(Exception, 'dangerous keywords'):
                execution.before_start()

    def test_workspaceless_jobs_still_check_login_acls(self) -> None:
        execution = self.make_job([self.web], team=False).create_execution()
        with patch('ops.models.job.match_rejected_login_asset_acl',
                   return_value=(self.web, LoginAssetPolicy(()))), self.assertRaises(Exception):
            execution.check_login_asset_acls('127.0.0.1')


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class WorkspaceExecutionAPITests(WorkspaceExecutionTestCase):
    url = '/api/v1/ops/job-executions/'

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch('ops.api.job.run_ops_job_execution'))
        self.grant(self.secret)

    def test_member_with_run_role_runs_without_login_acl(self) -> None:
        job = self.make_job([self.secret])
        self.login(self.bob, 'ops.add_jobexecution', 'ops.view_jobexecution')
        with patch('ops.api.job.match_rejected_login_asset_acl') as login_acl:
            response = self.client.post(self.url, {'job': str(job.id)}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        login_acl.assert_not_called()

    def test_non_member_cannot_run_a_team_job(self) -> None:
        job = self.make_job([self.secret], creator=self.carol)
        self.login(self.carol, 'ops.add_jobexecution', 'ops.view_jobexecution')
        response = self.client.post(self.url, {'job': str(job.id)}, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(JobExecution.objects.filter(job_template=job).exists())

    def test_workspaceless_job_still_checks_login_acl(self) -> None:
        job = self.make_job([self.web], team=False)
        self.login(self.bob, 'ops.add_jobexecution', 'ops.view_jobexecution')
        with patch('ops.api.job.match_rejected_login_asset_acl', return_value=(None, None)) as login_acl:
            response = self.client.post(self.url, {'job': str(job.id)}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        login_acl.assert_called_once()

