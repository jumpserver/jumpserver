import json
import os
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from django.utils.translation import gettext

from accounts.models import Account
from assets.models import Asset, Node, Platform, PlatformAutomation, Protocol
from labels.models import Label, LabeledResource
from ops.const import Types
from ops.credentials import set_template_bindings
from ops.models import (
    Inventory, JobExecution, JobExecutionHost, JobTemplate, Project, ResourceRevision, Script, Variable, VariableSet,
)
from ops.revisions import (
    content_hash, diff_revisions, draft_content, has_unpublished_changes, publish, revert_draft,
)
from ops.run_options import limit_inventory_data
from ops.ansible.host_events import exact_host_patterns
from ops.targets import (
    TargetError, canonical_definition, clean_definition, clean_ranges, evaluate_targets, normalize_definition, structure_inventory,
)
from ops.tests.test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase
from orgs.utils import tmp_to_org
from perms.const import ActionChoices
from workspaces.const import WorkspaceAssetAction
from workspaces.models import Workspace, WorkspaceAssetGrant

INVENTORIES = '/api/v1/ops/inventories/'
TEMPLATES = '/api/v1/ops/job-templates/'
EXECUTIONS = '/api/v1/ops/job-executions/'
INVENTORY_PERMS = ('ops.view_inventory', 'ops.add_inventory', 'ops.change_inventory', 'ops.delete_inventory')
POOL_ERROR = 'The asset is not in the workspace asset pool, or the pool does not allow this action'


class InventoryTestCase(WorkspaceScopeTestCase):
    def setUp(self) -> None:
        super().setUp()
        PlatformAutomation.objects.update_or_create(platform=self.platform, defaults={'ansible_enabled': True})
        self.platform.refresh_from_db()
        self.data_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=self.data_dir, SECURITY_COMMAND_EXECUTION=True))
        self.enterContext(patch('ops.api.job.run_ops_job_execution'))
        for asset in (self.web, self.db):
            WorkspaceAssetGrant.objects.create(
                workspace=self.team, asset=asset, accounts=['ops'], actions=WorkspaceAssetAction.execute)
        self.prod = Label.objects.create(name='env', value='prod', org_id=self.org.id)
        for asset in (self.web, self.secret):
            self.label(asset, self.prod)

    def label(self, asset: Asset, label: Label) -> None:
        LabeledResource.objects.create(
            label=label, res_type=ContentType.objects.get_for_model(Asset), res_id=str(asset.id), org_id=self.org.id)

    def inventory(self, definition: dict, name: str = 'prod', workspace: Workspace | None = None) -> Inventory:
        inventory = Inventory.objects.create(
            name=name, definition=clean_definition(definition), workspace=workspace or self.team, creator=self.alice,
            org_id=self.org.id,
        )
        publish(inventory, self.alice)
        return inventory

    def template(self, **kwargs) -> JobTemplate:
        return self.make_job(self.bob, self.team, **kwargs)


class DefinitionTests(InventoryTestCase):
    def test_definitions_are_validated_and_normalized(self) -> None:
        definition = clean_definition({
            'assets': [str(self.db.id), str(self.db.id)],
            'groups': [{'name': 'web', 'assets': [{'id': str(self.web.id)}], 'vars': {'http_port': 8080},
                        'selector': {'labels': [str(self.prod.id)]}}],
            'vars': [{'name': 'ntp', 'value': '10.0.0.1'}],
        })
        self.assertEqual(definition['assets'], [str(self.db.id)])
        self.assertEqual(definition['groups'][0]['assets'], [str(self.web.id)])
        self.assertEqual(definition['groups'][0]['selector'], {'labels': [str(self.prod.id)]})
        self.assertEqual(definition['vars'], {'ntp': '10.0.0.1'})
        self.assertEqual(normalize_definition(definition), definition)

        cases = [
            ({'groups': [{'name': 'all'}]}, 'groups.0.name'),
            ({'groups': [{'name': 'web-servers'}]}, 'groups.0.name'),
            ({'groups': [{'name': 'web'}, {'name': 'web'}]}, 'groups.1.name'),
            ({'vars': {'ansible_host': 'x'}}, 'vars'),
            ({'vars': {'jms_job_id': 'x'}}, 'vars'),
            ({'groups': [{'name': 'web', 'vars': {'port': {'nested': 1}}}]}, 'groups.0.vars'),
            ({'groups': [{'name': 'web', 'selector': {'address': '10.*'}}]}, 'groups.0.selector'),
            ({'assets': ['not-a-uuid']}, 'assets'),
            ({'default_account': 'ops,root'}, 'default_account'),
            ({'default_account': ['ops', ' ']}, 'default_account'),
            ({'default_account': ['ops', 'a,b']}, 'default_account'),
            ({'default_account': [None]}, 'default_account'),
            ({'hosts': []}, 'targets'),
            ({'assets': [str(self.prod.id)]}, 'targets'),  # a label id is not an asset
        ]
        for data, key in cases:
            with self.subTest(data=data):
                with self.assertRaises(TargetError) as raised:
                    clean_definition(data)
                self.assertIn(key, raised.exception.detail)


class CanonicalTests(InventoryTestCase):
    """Equal definitions have one spelling, so hashes and diffs ignore order."""

    def definition(self, reverse: bool = False) -> dict:
        groups = [
            {'name': 'web', 'assets': [str(self.web.id)], 'vars': {'b': 2, 'a': 1},
             'selector': {'platforms': [10, 2], 'labels': [str(self.prod.id)]}},
            {'vars': {'z': 'x'}, 'name': 'db', 'nodes': [], 'assets': [str(self.db.id)]},
        ]
        global_vars = {'region': 'cn', 'ntp': '10.0.0.1'}
        if reverse:
            groups = [{k: g[k] for k in reversed(list(g))} for g in reversed(groups)]
            groups[1]['vars'] = {'a': 1, 'b': 2}
            global_vars = {'ntp': '10.0.0.1', 'region': 'cn'}
        return {'assets': [str(self.secret.id), str(self.db.id)], 'groups': groups, 'vars': global_vars}

    def test_definitions_have_one_spelling(self) -> None:
        one = clean_definition(self.definition(), check_references=False)
        two = clean_definition(self.definition(reverse=True), check_references=False)
        self.assertEqual(json.dumps(one), json.dumps(two))
        self.assertEqual([g['name'] for g in one['groups']], ['db', 'web'])
        self.assertEqual(list(one['vars']), ['ntp', 'region'])
        self.assertEqual(list(one['groups'][1]), ['name', 'assets', 'nodes', 'selector', 'vars'])
        self.assertEqual(list(one['groups'][1]['vars']), ['a', 'b'])
        self.assertEqual(one['groups'][1]['selector']['platforms'], [2, 10])
        self.assertEqual(canonical_definition(one), one)
        self.assertEqual(normalize_definition(json.loads(json.dumps(two))), one)
        # Errors keep the index of the group as sent.
        with self.assertRaises(TargetError) as raised:
            clean_definition({'groups': [{'name': 'zz'}, {'name': 'all'}]}, check_references=False)
        self.assertIn('groups.1.name', raised.exception.detail)

    def test_reordered_drafts_have_no_changes(self) -> None:
        definition = self.definition()
        for group in definition['groups']:
            group.get('selector', {}).pop('platforms', None)
        inventory = self.inventory(definition)
        # The database (jsonb) or a client may order keys and groups differently.
        reordered = json.loads(json.dumps(inventory.definition))
        reordered['groups'].reverse()
        reordered['groups'][0]['vars'] = dict(reversed(list(reordered['groups'][0]['vars'].items())))
        Inventory.objects.filter(id=inventory.id).update(definition=reordered)
        inventory.refresh_from_db()
        self.assertFalse(has_unpublished_changes(inventory))
        self.assertEqual(diff_revisions(inventory, 'latest', 'draft')['fields'], [])
        revision = inventory.latest_revision
        self.assertEqual(revision.content_hash, content_hash(revision.content))

    def test_diffs_show_the_changed_group_only(self) -> None:
        definition = {
            'groups': [{'name': 'web', 'assets': [str(self.web.id)], 'vars': {'port': 80, 'tier': 'a'}},
                       {'name': 'db', 'assets': [str(self.db.id)], 'vars': {'port': 5432}}],
            'vars': {'region': 'cn'},
        }
        inventory = self.inventory(definition)
        definition['groups'][1]['vars']['port'] = 5433
        definition['groups'].append({'name': 'cache', 'assets': [str(self.db.id)]})
        inventory.definition = clean_definition(definition)
        inventory.save()
        publish(inventory, self.alice)
        diff = diff_revisions(inventory, '1', '2')
        self.assertEqual([f['field'] for f in diff['fields']], ['groups.cache', 'groups.db'])
        cache, db = diff['fields']
        self.assertIsNone(cache['from'])
        self.assertEqual(cache['to']['name'], 'cache')
        self.assertEqual(db['from']['vars'], {'port': 5432})
        self.assertEqual(db['to']['vars'], {'port': 5433})
        changed = [line for line in db['diff'].splitlines() if line[:1] in '+-' and line[:3] not in ('+++', '---')]
        self.assertEqual(changed, ['-    "port": 5432', '+    "port": 5433'])

    def test_template_targets_diff_by_group(self) -> None:
        job = self.template()
        job.target_groups = clean_definition({'groups': [
            {'name': 'web', 'assets': [str(self.web.id)]}, {'name': 'db', 'assets': [str(self.db.id)]},
        ]})['groups']
        job.save()
        publish(job, self.bob)
        version = job.latest_revision.version
        job.target_groups = list(reversed(job.target_groups))
        job.target_vars = {'region': 'cn'}
        job.save()
        diff = diff_revisions(job, str(version), 'draft')
        self.assertEqual([f['field'] for f in diff['fields']], ['targets.vars'])


class EvaluationTests(InventoryTestCase):
    def test_inventory_direct_accounts_win_without_changing_order_or_groups(self) -> None:
        web, db = str(self.web.pk), str(self.db.pk)
        node = Node.org_root().create_child('app')
        self.web.nodes.add(node)
        self.db.nodes.add(node)
        ranges = [
            {'kind': 'nodes', 'ids': [str(node.pk)], 'account': 'node', 'group': 'app'},
            {'kind': 'labels', 'ids': [str(self.prod.pk)], 'account': 'label', 'group': 'prod'},
            {'kind': 'assets', 'ids': [db, web], 'account': ''},
            {'kind': 'assets', 'ids': [web], 'account': 'direct', 'group': 'web'},
            {'kind': 'assets', 'ids': [web], 'account': 'later'},
        ]

        def resolve(items: list[dict]) -> dict:
            plan = evaluate_targets({'default_account': 'fallback', 'ranges': items},
                                    workspace=self.team, user=None, account_mode='inventory')
            self.assertCountEqual(plan.asset_ids, [self.web.pk, self.db.pk])
            self.assertEqual(plan.groups_of(self.web.pk), ['app', 'prod', 'web'])
            return plan.accounts

        self.assertEqual(resolve(ranges), {web: 'direct', db: 'node'})
        self.assertEqual(resolve(ranges[3:] + ranges[:3]), {web: 'direct', db: 'node'})
        ranges[3]['account'] = ''
        self.assertEqual(resolve(ranges[:-1]), {web: 'node', db: 'node'})
        ranges[0]['account'] = ''
        self.assertEqual(resolve(ranges[:-1]), {web: 'label', db: 'fallback'})

    def test_required_only_accepts_booleans_on_explicit_assets(self) -> None:
        row = {'kind': 'assets', 'ids': [str(self.web.pk)], 'account': 'ops'}
        self.assertEqual(clean_ranges([{**row, 'required': False}]), [row])
        for invalid in ({'required': 'false'}, {'kind': 'nodes', 'required': True},
                        {'kind': 'labels', 'required': True}):
            with self.assertRaises(TargetError):
                clean_ranges([{**row, **invalid}])

    def test_single_assets_do_not_exhaust_the_dynamic_rule_limit(self) -> None:
        items = [{'kind': 'assets', 'ids': [str(uuid.uuid4())], 'account': f'user_{i}'} for i in range(60)]
        self.assertEqual(clean_ranges(items), items)
        with self.assertRaises(TargetError):
            clean_ranges(items, overrides=True)
        with self.assertRaises(TargetError):
            clean_ranges([dict(item, kind='nodes') for item in items])


    def test_named_ranges_union_members_and_keep_first_account(self) -> None:
        node = Node.org_root().create_child('inventory-node')
        self.web.nodes.add(node)
        self.db.nodes.add(node)
        selector = {'nodes': [str(node.pk)], 'labels': [str(self.prod.pk)], 'platforms': [self.platform.pk]}
        definition = clean_definition({
            'default_account': 'deploy',
            'ranges': [
                {'kind': 'selector', 'selector': selector, 'account': 'ops', 'group': 'prod'},
                {'kind': 'labels', 'ids': [str(self.prod.pk)], 'account': 'other', 'group': 'app'},
                {'kind': 'assets', 'ids': [str(self.web.pk), str(self.db.pk)], 'group': 'app'},
            ],
            'groups': [{'name': 'app', 'vars': {'port': 80}}],
        })
        self.assertEqual(normalize_definition(definition), definition)
        plan = evaluate_targets(definition, workspace=self.team, user=None, account_mode='inventory')
        self.assertEqual(plan.asset_ids, [self.web.pk, self.db.pk])
        self.assertEqual(plan.accounts, {str(self.web.pk): 'ops', str(self.db.pk): 'deploy'})
        self.assertEqual([(g.name, g.asset_ids) for g in plan.groups],
                         [('app', [self.web.pk, self.db.pk]), ('prod', [self.web.pk])])
        self.assertEqual(plan.groups[0].vars, {'jms_port': 80})
        self.assertEqual(plan.groups_of(self.web.pk), ['app', 'prod'])

    def test_bad_range_groups_and_filters_are_rejected(self) -> None:
        row = {'kind': 'assets', 'ids': [str(self.web.pk)], 'account': 'ops'}
        for invalid in [
            {**row, 'group': 'all'}, {**row, 'group': 'a-b'}, {**row, 'group': []},
            {'kind': 'selector', 'selector': {}}, {'kind': 'selector', 'selector': {'labels': ['broken']}},
            {'kind': 'selector', 'selector': {'platforms': [self.platform.pk]}, 'ids': []},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(TargetError):
                clean_definition({'ranges': [invalid]})
        with self.assertRaises(TargetError):
            clean_ranges([{**row, 'group': 'app'}], overrides=True)


    def test_team_selectors_stay_in_the_asset_pool(self) -> None:
        other = Platform.objects.create(name='Other Linux')
        PlatformAutomation.objects.update_or_create(platform=other, defaults={'ansible_enabled': True})
        Asset.objects.filter(id=self.db.id).update(platform=other)
        plan = evaluate_targets({
            'groups': [
                # secret also has the label but is not in the pool.
                {'name': 'prod', 'selector': {'labels': [str(self.prod.id)]}},
                {'name': 'other', 'selector': {'platforms': [other.id]}},
                {'name': 'static', 'assets': [str(self.secret.id)]},
                {'name': 'empty', 'selector': {}},
            ],
        }, workspace=self.team, user=None)
        groups = {g.name: g.asset_ids for g in plan.groups}
        self.assertEqual(groups['prod'], [self.web.id])
        self.assertEqual(groups['other'], [self.db.id])
        # Static assets are taken as given; the inventory excludes them with the reason.
        self.assertEqual(groups['static'], [self.secret.id])
        self.assertEqual(groups['empty'], [])
        # Hosts in group name order (groups are stored by name).
        self.assertEqual([g.name for g in plan.groups], ['empty', 'other', 'prod', 'static'])
        self.assertEqual(plan.asset_ids, [self.db.id, self.web.id, self.secret.id])

    def test_personal_selectors_use_the_users_permissions(self) -> None:
        plan = evaluate_targets(
            {'groups': [{'name': 'prod', 'selector': {'labels': [str(self.prod.id)]}}]}, workspace=None, user=self.bob)
        self.assertEqual(plan.groups[0].asset_ids, [self.web.id])
        plan = evaluate_targets(
            {'groups': [{'name': 'prod', 'selector': {'labels': [str(self.prod.id)]}}]}, workspace=None, user=self.carol)
        self.assertEqual(plan.groups[0].asset_ids, [])

    def test_nodes_expand_by_workspace_kind(self) -> None:
        node = Node.org_root().create_child('inventory-node')
        for asset in (self.web, self.secret):
            asset.nodes.add(node)
        definition = clean_definition({'assets': [str(self.db.id)], 'nodes': [str(node.id)]})
        by_node = {'ranges': [{'kind': 'nodes', 'ids': [str(node.id)], 'account': 'ops'}]}
        plan = evaluate_targets(by_node, workspace=None, user=self.bob)
        self.assertEqual(plan.accounts, {str(self.web.id): 'ops'})
        # Personal: direct assets plus the permitted assets under the node.
        plan = evaluate_targets(definition, workspace=None, user=self.bob)
        self.assertEqual(plan.asset_ids, [self.db.id, self.web.id])
        # Team: every asset under the node; those outside the pool are excluded later.
        plan = evaluate_targets(definition, workspace=self.team, user=None)
        self.assertEqual(set(plan.asset_ids), {self.db.id, self.web.id, self.secret.id})

    def test_missing_references_are_skipped(self) -> None:
        definition = clean_definition({'assets': [str(self.web.id), str(self.db.id)]})
        Asset.objects.filter(id=self.db.id).delete()
        plan = evaluate_targets(definition, workspace=self.team, user=None)
        self.assertEqual(plan.asset_ids, [self.web.id])
        self.assertEqual(plan.missing, {'assets': [str(self.db.id)]})


class StructureTests(InventoryTestCase):
    def test_groups_vars_and_precedence_in_the_inventory(self) -> None:
        plan = evaluate_targets(clean_definition({
            'assets': [str(self.db.id)],
            'groups': [
                {'name': 'web', 'assets': [str(self.web.id)], 'vars': {'port': '8080', 'cmd': '{{ lookup("pipe","id") }}'}},
                {'name': 'zz', 'assets': [str(self.web.id)], 'vars': {'port': '9090'}},
            ],
            'vars': {'region': 'target', 'port': '80'},
        }), workspace=self.team, user=None)
        data = {'all': {'hosts': {
            'pool-web': {'jms_asset': {'id': str(self.web.id)}},
            'pool-db': {'jms_asset': {'id': str(self.db.id)}},
        }}}
        structure_inventory(data, plan, {'jms_region': 'variable-set', 'jms_tier': 'gold'})
        root = data['all']
        # Variable sets first, then global target vars.
        self.assertEqual(root['vars'], {'jms_region': 'target', 'jms_tier': 'gold', 'jms_port': '80'})
        self.assertEqual(root['children']['web']['hosts'], {'pool-web': {}})
        self.assertNotIn('{{ lookup', root['children']['web']['vars']['jms_cmd'])
        # Several groups set port for web: the group that sorts last wins (Ansible's rule).
        self.assertEqual(plan.host_vars(self.web.id)['jms_port'], '9090')
        self.assertEqual(plan.host_vars(self.db.id)['jms_port'], '80')
        self.assertEqual(plan.conflicts(), [{'var': 'jms_port', 'groups': ['web', 'zz'], 'winner': 'zz', 'hosts': 1}])

        # Host limits keep groups consistent and accept @group.
        limited, dropped = limit_inventory_data(data, ['@web'])
        self.assertEqual(list(limited['all']['hosts']), ['pool-web'])
        self.assertEqual(dropped, ['pool-db'])
        limited, _dropped = limit_inventory_data(data, ['pool-db'])
        self.assertEqual(limited['all']['children']['web']['hosts'], {})
        # Retries match hosts by exact name, never groups.
        self.assertEqual(exact_host_patterns(['@web']), ['[@]web'])
        limited, _dropped = limit_inventory_data(data, exact_host_patterns(['@web']))
        self.assertEqual(limited['all']['hosts'], {})


class RunTests(InventoryTestCase):
    def run_job(self, job: JobTemplate, **data) -> JobExecution:
        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.post(EXECUTIONS, {'job': str(job.id), **data}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return JobExecution.objects.get(id=response.data['task_id'])

    def web_username(self, execution: JobExecution) -> str:
        account = execution.inventory.select_account(self.web)
        assert account is not None
        return account.username

    def write_inventory(self, execution: JobExecution) -> dict:
        path = os.path.join(self.data_dir, 'hosts.json')
        execution.inventory.write_to_file(path)
        from ops.models.job import structure_inventory_file
        structure_inventory_file(path, execution.target_plan, execution.run_bindings.variables)
        with open(path) as f:
            return json.load(f)

    def test_queued_run_never_adds_hosts_that_became_available_after_confirmation(self) -> None:
        self.enterContext(override_settings(ANSIBLE_DIR=self.data_dir))
        self.use(self.bob, self.team, JOB_PERMS)
        job = self.template()
        job.assets.add(self.db)
        publish(job, self.bob)
        Asset.objects.filter(pk=self.db.pk).update(is_active=False)
        preview = self.client.post(f'{TEMPLATES}{job.pk}/preview-run/', {}, format='json')
        self.assertEqual(preview.data['runnable'], 1)
        self.assertNotIn('confirmed_targets', preview.data)
        self.assertNotIn('account_id', preview.data['hosts'][0])
        execution = self.run_job(job, preview_hash=preview.data['preview_hash'])
        Asset.objects.filter(pk=self.db.pk).update(is_active=True)
        execution.before_start()
        execution.get_runner()
        self.assertEqual(list(execution.inventory_hosts), [self.web.name])
        self.assertEqual(execution.summary['target_count'], 1)

    def test_retry_source_and_latest_have_distinct_defaults_even_for_the_same_version(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        defaults = {'check': True, 'limit': [self.db.name], 'verbosity': 2}
        job = self.template(run_options=defaults)
        job.assets.add(self.db)
        Variable.objects.create(name='Region', var_name='region', default_value='west',
                                job_template=job, creator=self.bob)
        publish(job, self.bob)
        overrides = {'check': False, 'limit': [self.web.name], 'verbosity': 0}
        initial = self.client.post(f'{TEMPLATES}{job.pk}/preview-run/', {'run_options': overrides}, format='json')
        source = self.run_job(job, parameters={'region': 'east'}, run_options=overrides,
                              preview_hash=initial.data['preview_hash'])
        source.set_error('failed')
        url = f'{EXECUTIONS}{source.pk}/'
        for revision, options, host, region in (
            ('source', {'limit': [self.web.name]}, self.web, 'east'),
            ('latest', defaults, self.db, 'west'),
        ):
            with self.subTest(revision=revision):
                data = {'revision': revision, 'scope': 'all'}
                preview = self.client.post(url + 'preview-retry/', data, format='json')
                self.assertEqual(preview.status_code, 200, preview.data)
                self.assertEqual(preview.data['run_options'], options)
                self.assertEqual(preview.data['fields']['region']['default'], region)
                self.assertEqual([h['asset_id'] for h in preview.data['hosts']], [str(host.id)])
                # One target in each preview, but the latest defaults select a different asset.
                self.assertEqual(preview.data['expanded_targets'], revision == 'latest')
                response = self.client.post(url + 'retry/', {
                    **data, 'preview_hash': preview.data['preview_hash'],
                }, format='json')
                self.assertEqual(response.status_code, 201, response.data)
                retry = JobExecution.objects.get(pk=response.data['id'])
                self.assertEqual(retry.run_options, options)
                self.assertEqual(retry.parameters['jms_region'], region)
                self.assertEqual(list(retry.confirmed_targets), [str(host.id)])

    def test_latest_retry_expands_only_all_hosts_and_respects_failed_scope(self) -> None:
        job = self.template()
        source = self.run_job(job, run_options={'check': True, 'limit': [self.web.name]})
        source.set_error('failed')
        JobExecutionHost.objects.create(execution=source, asset=self.web, host=self.web.name, status='failed')
        job.assets.add(self.db)
        publish(job, self.bob)
        url = f'{EXECUTIONS}{source.pk}/'
        data = {'revision': 'latest', 'scope': 'failed'}
        failed = self.client.post(url + 'preview-retry/', data, format='json')
        self.assertEqual(failed.status_code, 200, failed.data)
        self.assertFalse(failed.data['check'])
        self.assertFalse(failed.data['expanded_targets'])
        self.assertEqual([h['asset_id'] for h in failed.data['hosts']], [str(self.web.id)])
        response = self.client.post(url + 'retry/', {
            **data, 'preview_hash': failed.data['preview_hash'],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        retry = JobExecution.objects.get(pk=response.data['id'])
        self.assertEqual(retry.retry_targets, {self.web.name: str(self.web.id)})
        self.assertEqual(retry.run_options, {})
        retry.set_error('failed')
        # Rerunning a failed-only retry preserves its subset unless explicitly using the current job.
        again = f'{EXECUTIONS}{retry.pk}/preview-retry/'
        self.assertEqual(self.client.post(again, {'scope': 'all'}, format='json').data['runnable'], 1)
        latest = self.client.post(again, {'scope': 'all', 'revision': 'latest'}, format='json')
        self.assertEqual(latest.data['runnable'], 2)
        self.assertTrue(latest.data['expanded_targets'])
        job.assets.remove(self.web)
        publish(job, self.bob)
        self.assertEqual(self.client.post(url + 'preview-retry/', data, format='json').data['runnable'], 0)

    def test_retry_expansion_without_a_confirmed_target_snapshot(self) -> None:
        job = self.template()
        source = self.run_job(job)
        JobExecution.objects.filter(pk=source.pk).update(status='failed', summary={'target_count': 1})
        url = f'{EXECUTIONS}{source.pk}/preview-retry/'
        data = {'scope': 'all', 'revision': 'latest'}
        self.assertFalse(self.client.post(url, data, format='json').data['expanded_targets'])
        job.assets.add(self.db)
        publish(job, self.bob)
        self.assertTrue(self.client.post(url, data, format='json').data['expanded_targets'])
        # Deleting the original asset can leave a host result with a null asset ID.
        JobExecutionHost.objects.create(execution=source, host='removed', asset=None)
        job.assets.remove(self.web)
        publish(job, self.bob)
        changed = self.client.post(url, data, format='json')
        self.assertEqual(changed.data['runnable'], 1)
        self.assertTrue(changed.data['expanded_targets'])

    def test_latest_retry_accepts_new_inputs_and_options_after_preview(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        job = self.template()
        source = job.create_execution(self.bob)
        source.set_error('failed')
        Variable.objects.create(name='Region', var_name='region', required=True, job_template=job, creator=self.bob)
        Variable.objects.create(name='Token', var_name='token', type='secret', required=True,
                                job_template=job, creator=self.bob)
        publish(job, self.bob)
        url = f'{EXECUTIONS}{source.pk}/'
        data = {'revision': 'latest', 'scope': 'all', 'run_options': {'check': True}}
        preview = self.client.post(url + 'preview-retry/', data, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertTrue(preview.data['fields']['region']['required'])
        self.assertTrue(preview.data['fields']['token']['write_only'])
        response = self.client.post(url + 'retry/', {
            **data, 'preview_hash': preview.data['preview_hash'], 'parameters': {'region': 'west', 'token': 'private'},
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        retry = JobExecution.objects.get(pk=response.data['id'])
        self.assertTrue(retry.run_options['check'])
        self.assertEqual(retry.parameters['jms_region'], 'west')
        self.assertNotIn('private', str(response.data))
        retry.set_error('failed')
        again = self.client.post(f'{EXECUTIONS}{retry.pk}/preview-retry/', {'scope': 'all'}, format='json')
        self.assertEqual(again.data['fields']['region']['default'], 'west')
        self.assertNotIn('private', str(again.data))
        self.assertFalse(again.data['fields']['token'].get('default'))

    def test_failed_retry_runner_excludes_successful_asset_with_matching_address(self) -> None:
        self.enterContext(override_settings(ANSIBLE_DIR=self.data_dir))
        Asset.objects.filter(pk=self.db.pk).update(address=self.web.name)
        job = self.template()
        job.assets.add(self.db)
        publish(job, self.bob)
        source = self.run_job(job)
        JobExecution.objects.filter(pk=source.pk).update(status='failed')
        JobExecutionHost.objects.create(execution=source, asset=self.web, host=self.web.name, status='failed')
        JobExecutionHost.objects.create(execution=source, asset=self.db, host=self.db.name, status='ok')
        response = self.client.post(f'{EXECUTIONS}{source.pk}/retry/', {'scope': 'failed'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        retry = JobExecution.objects.get(pk=response.data['id'])
        retry.get_runner()
        with open(retry.inventory_path) as stream:
            self.assertEqual(list(json.load(stream)['all']['hosts']), [self.web.name])
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).delete()
        retry = JobExecution.objects.get(pk=retry.pk)
        with self.assertRaises(ValueError):
            retry.get_runner()

    def test_inventory_is_module_independent_but_jobs_check_their_module(self) -> None:
        Protocol.objects.filter(asset=self.db).update(name='mysql', port=3306)
        definition = {'ranges': [{'kind': 'assets', 'ids': [str(self.db.id)], 'account': 'ops'}]}
        inventory = self.inventory(definition)
        self.use(self.alice, self.team, INVENTORY_PERMS + JOB_PERMS)
        with patch('ops.ansible.inventory.JMSInventory.get_classified_hosts', side_effect=AssertionError):
            draft = self.client.post(f'{INVENTORIES}preview/', {'definition': definition, 'module': 'shell'}, format='json')
            saved = self.client.get(f'{INVENTORIES}{inventory.id}/preview/?revision=latest')
        for response in (draft, saved):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertFalse(response.data['preflight'])
            self.assertEqual(response.data['hosts'][0]['account'], 'ops')
        response = self.client.post(f'{TEMPLATES}preview-targets/', {
            'inventory': str(inventory.id), 'module': 'shell',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['preflight'])
        self.assertEqual(response.data['runnable'], 0)
        self.assertIn('shell', response.data['excluded'][0]['error'])

    def test_job_preview_uses_script_revision_or_playbook_instead_of_hidden_module(self) -> None:
        script = Script.objects.create(name='inspect', module='mysql', args='select 1', creator=self.alice,
                                       workspace=self.team)
        publish(script, self.alice)
        script.module = 'shell'
        script.save()
        self.use(self.alice, self.team, INVENTORY_PERMS + JOB_PERMS)
        data = {'targets': {'assets': [str(self.web.id)]}, 'runas': 'ops', 'module': 'shell',
                'script': str(script.id)}
        url = f'{TEMPLATES}preview-targets/'
        published = self.client.post(url, data, format='json')
        self.assertEqual(published.status_code, 200, published.data)
        self.assertIn('mysql', published.data['excluded'][0]['error'])
        draft = self.client.post(url, {**data, 'script_revision': 'draft'}, format='json')
        self.assertEqual(draft.data['hosts'][0]['account'], 'ops')
        playbook = self.client.post(url, {**data, 'type': 'playbook', 'module': 'mysql'}, format='json')
        self.assertEqual(playbook.data['runnable'], 1, playbook.data)

    def test_ranges_apply_in_order_and_overrides_cannot_expand_or_escalate(self) -> None:
        web, db = str(self.web.id), str(self.db.id)
        ranges = [{'kind': 'labels', 'ids': [str(self.prod.id)], 'account': 'ops'},
                  {'kind': 'assets', 'ids': [web], 'account': 'root'}]
        job = self.template(target_ranges=ranges, runas='root')
        job.assets.clear()
        publish(job, self.bob)
        execution = self.run_job(job)
        self.assertEqual(execution.target_plan.asset_ids, [self.web.id])
        self.assertEqual(execution.target_plan.accounts, {web: 'ops'})
        self.assertEqual(self.web_username(execution), 'ops')
        job.account_mode = 'custom'
        job.account_overrides = [{'kind': 'assets', 'ids': [db, web], 'account': 'root'}]
        job.runas = 'ops'
        job.save()
        version, _ = publish(job, self.bob)
        execution = self.run_job(job)
        self.assertEqual(execution.target_plan.asset_ids, [self.web.id])
        self.assertEqual(execution.target_plan.accounts, {web: 'root'})
        self.assertIsNone(execution.inventory.select_account(self.web))
        job.account_mode = 'uniform'
        job.account_overrides = []
        job.save()
        publish(job, self.bob)
        execution = self.run_job(job)
        self.assertEqual(execution.target_plan.accounts, {})
        self.assertEqual(self.web_username(execution), 'ops')
        revert_draft(job, version, self.bob)
        job.refresh_from_db()
        self.assertEqual(job.account_mode, 'uniform')
        self.assertEqual(job.account_overrides, [])
        self.assertEqual(job.target_ranges, ranges)

    def test_confirmation_uses_published_accounts_and_retry_scope(self) -> None:
        self.use(self.alice, self.team, INVENTORY_PERMS + JOB_PERMS)
        job = self.template()
        job.assets.set([self.web])
        revision, _ = publish(job, self.bob)
        job.assets.clear()
        response = self.client.post(f'{TEMPLATES}{job.pk}/preview-run/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['versions']['template'], revision.version)
        self.assertTrue(response.data['changed'])
        self.assertEqual(response.data['accounts'], {'ops': 1})
        with tmp_to_org(self.org):
            execution = job.create_execution(creator=self.alice)
            execution.retry_targets = {'another': None}
            execution.save(update_fields=['retry_targets'])
        retry = self.client.post(f'/api/v1/ops/job-executions/{execution.pk}/preview-retry/',
                                 {'scope': 'all'}, format='json')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data['runnable'], 0)
        self.assertEqual(job.executions.count(), 1)

    def test_job_api_ranges_and_account_overrides(self) -> None:
        self.use(self.alice, self.team, INVENTORY_PERMS + JOB_PERMS)
        rule = {'kind': 'assets', 'ids': [str(self.web.id)], 'account': 'ops'}
        response = self.client.post(TEMPLATES, {
            'name': 'by label', 'type': 'adhoc', 'module': 'shell', 'args': 'id', 'runas': 'root',
            'runas_policy': 'skip', 'is_periodic': False, 'account_mode': 'custom', 'account_overrides': [rule],
            'targets': {'ranges': [{'kind': 'labels', 'ids': [str(self.prod.id)]}]},
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        url = f"{TEMPLATES}{response.data['id']}/"
        saved = self.client.get(url).data
        self.assertEqual(saved['targets']['ranges'][0]['kind'], 'labels')
        self.assertIn(str(self.web.id), saved['target_refs']['assets'])
        self.assertEqual(saved['account_overrides'], [rule])
        preview = self.client.get(f'{url}preview-targets/?revision=latest')
        self.assertEqual(preview.data['runnable'], 1, preview.data)
        self.assertEqual(preview.data['hosts'][0]['account'], 'ops')
        self.assertEqual(self.client.patch(url, {'account_overrides': []}, format='json').status_code, 400)

    def test_inline_groups_variable_sets_and_parameters(self) -> None:
        job = self.template(args='echo {{ region }} {{ port }} {{ tier }}')
        job.target_groups = [{'name': 'web', 'assets': [str(self.web.id)], 'nodes': [], 'selector': {},
                              'vars': {'port': '8080', 'size': 'group'}}]
        job.target_vars = {'region': 'target'}
        job.save()
        job.assets.set([])
        variable_set = VariableSet.objects.create(
            name='vs', workspace=self.team, creator=self.alice,
            variables=[{'name': 'region', 'value': 'vs', 'secret': False},
                       {'name': 'tier', 'value': 'gold', 'secret': False}])
        set_template_bindings(job, [variable_set], [])
        Variable.objects.create(job_template=job, name='Size', var_name='size')  # empty: keeps the group value
        Variable.objects.create(job_template=job, name='Tier', var_name='tier', default_value='param')
        publish(job, self.bob)
        execution = self.run_job(job)
        self.assertEqual(execution.inventory_vars, {'jms_region': 'target', 'jms_tier': 'gold'})
        self.assertNotIn('jms_size', execution.extra_vars)
        self.assertEqual(execution.extra_vars['jms_tier'], 'param')
        self.assertEqual(execution.rendered_args, 'echo target 8080 param')
        data = self.write_inventory(execution)
        self.assertEqual(list(data['all']['children']['web']['hosts']), ['pool-web'])
        self.assertEqual(data['all']['children']['web']['vars'], {'jms_port': '8080', 'jms_size': 'group'})

        # Ad hoc commands need one value on every host.
        job.target_groups = job.target_groups + [
            {'name': 'db', 'assets': [str(self.db.id)], 'nodes': [], 'selector': {}, 'vars': {'port': '3306'}}]
        job.save()
        publish(job, self.bob)
        execution = self.run_job(job)
        with self.assertRaisesRegex(ValueError, 'different values'):
            execution.rendered_args

        # Narrowed to one group, only its hosts count.
        job.target_group = 'db'
        job.save()
        publish(job, self.bob)
        self.assertEqual(job.latest_revision.content['target_group'], 'db')
        execution = self.run_job(job)
        self.assertEqual(execution.target_group, 'db')
        self.assertEqual(execution.rendered_args, 'echo target 3306 param')

    def test_runtime_group_defaults_to_all_and_follows_confirmation_and_retry(self) -> None:
        self.enterContext(override_settings(ANSIBLE_DIR=self.data_dir))
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        inventory = self.inventory({'default_account': 'ops', 'groups': [
            {'name': 'web', 'assets': [str(self.web.pk)]}, {'name': 'db', 'assets': [str(self.db.pk)]},
        ]})
        created = self.client.post(TEMPLATES, {
            'name': 'group picker', 'module': 'shell', 'type': 'adhoc', 'args': 'id', 'is_periodic': False,
            'inventory': str(inventory.pk), 'run_options': {'prompt_target_group': True},
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        job = JobTemplate.objects.get(pk=created.data['id'])
        url = f'{TEMPLATES}{job.pk}/preview-run/'
        full = self.client.post(url, {}, format='json').data
        self.assertEqual(full['runnable'], 2)
        self.assertEqual(full['target_group'], '')
        data = {'run_options': {'target_group': 'web'}}
        preview = self.client.post(url, data, format='json').data
        self.assertCountEqual(preview['target_group_choices'], ['web', 'db'])
        self.assertEqual([host['asset_id'] for host in preview['hosts']], [str(self.web.pk)])
        stale = self.client.post(EXECUTIONS, {
            'job': str(job.pk), **data, 'preview_hash': full['preview_hash'],
        }, format='json')
        self.assertEqual(stale.status_code, 400)
        execution = self.run_job(job, **data, preview_hash=preview['preview_hash'])
        execution.get_runner()
        self.assertEqual(list(execution.inventory_hosts), [self.web.name])
        execution.set_error('failed')
        retry = f'{EXECUTIONS}{execution.pk}/preview-retry/'
        self.assertEqual(self.client.post(retry, {'scope': 'all'}, format='json').data['target_group'], 'web')
        reset = self.client.post(retry, {'scope': 'all', 'run_options': {'target_group': ''}}, format='json')
        self.assertEqual(reset.data['runnable'], 2)
        invalid = {'job': str(job.pk), 'run_options': {'target_group': 'unknown'}}
        self.assertEqual(self.client.post(EXECUTIONS, invalid, format='json').status_code, 400)

    def test_fixed_group_cannot_be_overridden_by_runtime_options(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        inventory = self.inventory({'groups': [
            {'name': 'web', 'assets': [str(self.web.pk)]}, {'name': 'db', 'assets': [str(self.db.pk)]},
        ]})
        job = self.template(inventory=inventory, target_group='web')
        options = {'prompt_target_group': True, 'target_group': 'db'}
        response = self.client.post(EXECUTIONS, {'job': str(job.pk), 'run_options': options}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(job.executions.exists())

    def test_inventory_group_selection_matches_preview_and_runner(self) -> None:
        self.enterContext(override_settings(ANSIBLE_DIR=self.data_dir))
        web, db = str(self.web.pk), str(self.db.pk)
        inventory = self.inventory({
            'ranges': [{'kind': 'assets', 'ids': [web, db], 'account': 'ops', 'required': True}],
            'groups': [{'name': 'web', 'assets': [web]}, {'name': 'Web', 'assets': [db]}],
        })
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        preview_url = TEMPLATES + 'preview-targets/'
        data = {'module': 'shell', 'inventory': str(inventory.id)}
        full = self.client.post(preview_url, data, format='json')
        self.assertEqual(full.status_code, 200, full.data)
        self.assertEqual(full.data['target_group'], '')
        self.assertCountEqual([g['name'] for g in full.data['groups']], ['Web', 'web'])
        self.assertCountEqual([h['asset_id'] for h in full.data['hosts']], [web, db])
        data['target_group'] = 'web'
        for kind in ['adhoc', 'playbook']:
            preview = self.client.post(preview_url, {**data, 'type': kind}, format='json')
            self.assertEqual(preview.status_code, 200, preview.data)
            self.assertEqual([h['asset_id'] for h in preview.data['hosts']], [web])
            self.assertEqual([g['name'] for g in preview.data['groups']], ['web'])
            self.assertFalse(preview.data['required_error'])
        created = self.client.post(TEMPLATES, {
            **data, 'name': 'restricted', 'type': 'adhoc', 'args': 'id', 'is_periodic': False,
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        job = JobTemplate.objects.get(pk=created.data['id'])
        self.assertEqual(job.account_mode, 'inventory')
        self.assertEqual(job.latest_revision.content['target_group'], 'web')
        url = f'{TEMPLATES}{job.pk}/'
        for response in (self.client.get(url + 'preview-targets/'),
                         self.client.post(url + 'preview-run/', {}, format='json')):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['target_group'], 'web')
            self.assertEqual([(h['asset_id'], h['account']) for h in response.data['hosts']], [(web, 'ops')])
        execution = self.run_job(job)
        execution.get_runner()
        self.assertEqual([h['asset_id'] for h in execution.inventory_hosts.values()], [web])
        self.assertEqual(execution.summary['target_group'], 'web')
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        inventory.definition['groups'] = []
        inventory.save()
        publish(inventory, self.alice)
        self.assertEqual(self.client.post(preview_url, data, format='json').status_code, 400)
        self.assertEqual(self.client.patch(url, {'target_group': 'web'}, format='json').status_code, 400)
        pinned = self.client.patch(url, {'inventory_revision': 1, 'target_group': 'web'}, format='json')
        self.assertEqual(pinned.status_code, 200, pinned.data)
        reset = self.client.patch(url, {'target_group': ''}, format='json')
        self.assertEqual(reset.status_code, 200, reset.data)
        self.assertEqual(self.client.get(url + 'preview-targets/').data['runnable'], 2)

    def test_playbook_runs_with_only_the_selected_inventory_group(self) -> None:
        self.enterContext(override_settings(ANSIBLE_DIR=self.data_dir))
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS + ('ops.view_project',))
        project = Project.objects.create(name='deploy', creator=self.alice, workspace=self.team)
        path = Path(project.work_dir) / 'main.yml'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('- hosts: all\n  tasks: []\n')
        publish(project, self.alice)
        inventory = self.inventory({
            'default_account': 'ops', 'assets': [str(self.db.pk)],
            'groups': [{'name': 'web', 'assets': [str(self.web.pk)]}],
        })
        created = self.client.post(TEMPLATES, {
            'name': 'deploy', 'type': 'playbook', 'project': str(project.pk), 'args': '',
            'inventory': str(inventory.pk), 'account_mode': 'inventory', 'target_group': 'web', 'is_periodic': False,
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        job = JobTemplate.objects.get(pk=created.data['id'])
        execution = self.run_job(job)
        execution.get_runner()
        self.assertEqual([h['asset_id'] for h in execution.inventory_hosts.values()], [str(self.web.pk)])

    def test_target_groups_of_ad_hoc_templates(self) -> None:
        inventory = self.inventory({'groups': [{'name': 'web', 'assets': [str(self.web.id)]}]})
        self.use(self.bob, self.team, JOB_PERMS)
        data = {'name': 'grouped', 'type': 'adhoc', 'module': 'shell', 'args': 'id', 'runas': 'ops',
                'runas_policy': 'skip', 'inventory': str(inventory.id), 'target_group': 'db', 'is_periodic': False}
        response = self.client.post(TEMPLATES, data, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('target_group', response.data)
        data['target_group'] = 'web'
        response = self.client.post(TEMPLATES, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual(job.target_group, 'web')
        # Switching to inline targets without the group clears nothing silently: it is checked.
        response = self.client.patch(f'{TEMPLATES}{job.id}/', {
            'inventory': None, 'targets': {'assets': [str(self.web.id)]}}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('target_group', response.data)
        response = self.client.patch(f'{TEMPLATES}{job.id}/', {
            'inventory': None, 'targets': {'assets': [str(self.web.id)]}, 'target_group': ''}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        # Templates without the group in their content keep their hash.
        job.refresh_from_db()
        self.assertNotIn('target_group', draft_content(job)[0])

    def test_deleting_an_inventory_removes_its_revisions(self) -> None:
        inventory = self.inventory({'assets': [str(self.web.id)]})
        pk = inventory.pk
        inventory.delete()
        self.assertFalse(ResourceRevision.objects.filter(resource_type='inventory', resource_id=pk).exists())

    def test_required_asset_survives_dynamic_membership_changes_and_blocks_partial_runs(self) -> None:
        self.enterContext(override_settings(ANSIBLE_DIR=self.data_dir))
        web, db = str(self.web.pk), str(self.db.pk)
        node = Node.org_root().create_child('app')
        self.web.nodes.add(node)
        self.db.nodes.add(node)
        inventory = self.inventory({'default_account': 'ops', 'ranges': [
            {'kind': 'nodes', 'ids': [str(node.pk)]},
            {'kind': 'labels', 'ids': [str(self.prod.pk)]},
            {'kind': 'assets', 'ids': [web], 'required': True},
        ]})
        job = self.template(inventory=inventory, account_mode='inventory')
        publish(job, self.bob)
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        url = f'{INVENTORIES}{inventory.pk}/preview/?revision=latest'
        preview = self.client.get(url).data
        self.assertFalse(preview['required_error'])
        hosts = {h['asset_id']: h for h in preview['hosts']}
        self.assertTrue(hosts[web]['required'])
        self.assertFalse(hosts[db]['required'])
        self.assertCountEqual(hosts[web]['sources'], ['nodes', 'labels', 'assets'])
        self.web.nodes.remove(node)
        LabeledResource.objects.filter(label=self.prod, res_id=web).delete()
        run = self.run_job(job)
        self.assertEqual(run.target_plan.sources[web], ['assets'])
        run.get_runner()
        self.assertEqual({h['asset_id'] for h in run.inventory_hosts.values()}, {web, db})

        denied = self.run_job(job)
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).delete()
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        preview = self.client.get(url).data
        self.assertEqual([h['asset_id'] for h in preview['hosts']], [db])
        self.assertIn(self.web.name, preview['required_error'])
        self.assertIn(POOL_ERROR, preview['required_error'])
        quick = self.client.get(f'{INVENTORIES}{inventory.pk}/quick-targets/').data
        self.assertIn(self.web.name, quick['required_error'])
        with patch('ops.ansible.runner.AdHocRunner') as runner:
            with self.assertRaisesRegex(ValueError, 'Required assets unavailable'):
                denied.get_runner()
            runner.assert_not_called()
        self.assertFalse(os.path.exists(denied.inventory_path))

    def test_required_missing_inactive_and_account_unavailable(self) -> None:
        self.enterContext(override_settings(ANSIBLE_DIR=self.data_dir))
        web, db = str(self.web.pk), str(self.db.pk)
        inventory = self.inventory({'default_account': 'ops', 'assets': [db], 'ranges': [
            {'kind': 'assets', 'ids': [web], 'account': 'unavailable', 'required': True},
        ]})
        job = self.template(inventory=inventory, account_mode='inventory')
        publish(job, self.bob)
        for state in ['account', 'inactive', 'deleted']:
            with self.subTest(state=state):
                if state == 'inactive':
                    Asset.objects.filter(pk=web).update(is_active=False)
                elif state == 'deleted':
                    Asset.objects.filter(pk=web).delete()
                run = self.run_job(job)
                with self.assertRaisesRegex(ValueError, 'Required assets unavailable'):
                    run.get_runner()
                self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
                preview = self.client.get(f'{INVENTORIES}{inventory.pk}/preview/?revision=latest').data
                self.assertIn(web if state == 'deleted' else self.web.name, preview['required_error'])
                if state == 'deleted':
                    self.assertIn(gettext('Asset not found'), preview['required_error'])
                elif state == 'inactive':
                    self.assertIn(gettext('The asset is inactive'), preview['required_error'])
                else:
                    self.assertIn(gettext('No account available'), preview['required_error'])
                self.assertEqual(preview['runnable'], 1)

    def test_quick_runs_keep_required_assets_until_execution(self) -> None:
        self.enterContext(override_settings(ANSIBLE_DIR=self.data_dir))
        self.use(self.bob, self.team, JOB_PERMS)
        web, db = str(self.web.pk), str(self.db.pk)
        data = {
            'type': Types.adhoc, 'module': 'shell', 'args': 'id', 'instant': True,
            'is_periodic': False, 'assets': [web, db], 'account_mode': 'custom',
            'account_overrides': [
                {'kind': 'assets', 'ids': [web], 'account': 'ops', 'required': True},
                {'kind': 'assets', 'ids': [db], 'account': 'ops'},
            ],
        }
        response = self.client.post(TEMPLATES, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        run = JobExecution.objects.get(pk=response.data['task_id'])
        self.assertEqual(run.current_job.get_target_plan().required_ids, {web})
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).delete()
        with self.assertRaisesRegex(ValueError, 'Required assets unavailable'):
            run.get_runner()

    def test_inventory_preview_and_run_agree_on_asset_account_priority(self) -> None:
        web = str(self.web.pk)
        definition = {
            'default_account': 'ops',
            'ranges': [
                {'kind': 'labels', 'ids': [str(self.prod.pk)], 'account': 'missing'},
                {'kind': 'assets', 'ids': [web], 'account': 'ops'},
            ],
        }
        inventory = self.inventory(definition)
        job = self.template(inventory=inventory, account_mode='inventory')
        publish(job, self.bob)
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        for preview in (
            self.client.post(INVENTORIES + 'preview/', {'definition': definition}, format='json'),
            self.client.get(f'{INVENTORIES}{inventory.pk}/preview/?revision=latest'),
        ):
            self.assertEqual(preview.status_code, 200, preview.data)
            self.assertEqual([(h['asset_id'], h['account']) for h in preview.data['hosts']], [(web, 'ops')])
        execution = self.run_job(job)
        self.assertEqual(execution.target_plan.accounts, {web: 'ops'})
        self.assertEqual(self.web_username(execution), 'ops')

    def test_ordered_defaults_use_only_available_granted_accounts_before_acl(self) -> None:
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        web, db = str(self.web.pk), str(self.db.pk)
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).update(accounts=['@ALL'])
        definition: dict = {'default_account': [' missing ', 'root', 'ops', 'root'], 'assets': [web, db]}
        result = self.client.post(INVENTORIES, {'name': 'fixed', 'definition': definition}, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        inventory = Inventory.objects.get(pk=result.data['id'])
        self.assertNotIn('default_account', inventory.latest_revision.content)
        expected = {web: 'root', db: 'ops'}
        for preview in (
            self.client.post(INVENTORIES + 'preview/', {'definition': definition}, format='json'),
            self.client.get(f'{INVENTORIES}{inventory.pk}/preview/?revision=latest'),
        ):
            self.assertEqual(preview.status_code, 200, preview.data)
            self.assertEqual({h['asset_id']: h['account'] for h in preview.data['hosts']}, expected)
        with tmp_to_org(self.org):
            job = self.template(inventory=inventory, account_mode='inventory')
            execution = self.run_job(job)
        self.assertEqual(execution.target_plan.accounts, expected)
        self.assertEqual(execution.acl_account(self.db), 'ops')
        self.assertEqual(self.web_username(execution), 'root')
        definition['ranges'] = [{'kind': 'assets', 'ids': [web], 'account': 'missing'}]
        definition['default_account'] = ['root', 'missing']
        self.use(self.bob, self.team, INVENTORY_PERMS)
        preview = self.client.post(INVENTORIES + 'preview/', {'definition': definition}, format='json')
        self.assertEqual(preview.data['runnable'], 0)
        self.assertEqual(preview.data['excluded_count'], 2)

        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).update(accounts=['ops'])
        saved = self.client.get(f'{INVENTORIES}{inventory.pk}/preview/?revision=latest')
        self.assertEqual([(h['asset_id'], h['account']) for h in saved.data['hosts']], [(db, 'ops')])
        self.assertEqual([(h['asset_id'], h['account']) for h in saved.data['excluded']], [(web, 'root')])

    def test_personal_preflight_checks_the_fallback_username(self) -> None:
        from ops.api.job import LoginAssetACLCheckMixin
        workspace = Workspace.objects.get_or_create_personal(self.bob)
        inventory = self.inventory({'assets': [str(self.web.pk)], 'default_account': ['root', 'ops']},
                                   workspace=workspace)
        job = self.make_job(self.bob, workspace, inventory=inventory, account_mode='inventory')
        with patch('ops.api.job.match_rejected_login_asset_acl', return_value=(None, None)) as check:
            LoginAssetACLCheckMixin().check_job_run_perms(self.bob, job, '127.0.0.1')
        self.assertEqual(check.call_args.kwargs['accounts'], {str(self.web.pk): 'ops'})

    def test_inventory_accounts_follow_published_revisions_and_never_fall_back(self) -> None:
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        definition = {
            'default_account': ' ops ',
            'groups': [{'name': 'web', 'assets': [str(self.web.id)]}],
            'ranges': [{'kind': 'assets', 'ids': [str(self.db.id)], 'account': 'missing'}],
        }
        created = self.client.post(INVENTORIES, {'name': 'prod', 'definition': definition}, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        inventory = Inventory.objects.get(pk=created.data['id'])
        self.assertNotIn('default_account', inventory.definition)
        data = {'inventory': str(inventory.id), 'module': 'shell', 'type': 'adhoc', 'account_mode': 'inventory'}
        response = self.client.post(TEMPLATES, {**data, 'name': 'test', 'args': 'id', 'is_periodic': False},
                                    format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(pk=response.data['id'])
        self.assertEqual(job.account_mode, 'inventory')
        self.assertNotIn('runas', job.latest_revision.content)
        self.assertNotIn('runas_policy', job.latest_revision.content)
        url = f'{TEMPLATES}{job.pk}/'
        for bad in ({'inventory': None}, {'target_group': 'missing'}, {'account_overrides': definition['ranges']}):
            self.assertEqual(self.client.patch(url, bad, format='json').status_code, 400)
        self.assertEqual(inventory.definition['ranges'][-1]['account'], 'ops')
        inventory.definition['ranges'][-1]['account'] = 'missing'
        inventory.save()
        for preview in (
            self.client.get(f'{INVENTORIES}{inventory.pk}/preview/?revision=latest'),
            self.client.post(f'{TEMPLATES}preview-targets/', data, format='json'),
            self.client.get(url + 'preview-targets/'),
        ):
            self.assertEqual(preview.status_code, 200, preview.data)
            self.assertEqual([h['account'] for h in preview.data['hosts']], ['ops'])
            self.assertEqual([h['account'] for h in preview.data['excluded']], ['missing'])
        for draft in (False, True):
            execution = self.run_job(job, draft=draft)
            self.assertEqual(execution.inventory_revision.version, 1)
            self.assertEqual(execution.acl_account(self.web), 'ops')
            self.assertEqual(self.web_username(execution), 'ops')
            self.assertIsNone(execution.inventory.select_account(self.db))
        publish(inventory, self.bob)
        self.assertIsNone(self.run_job(job).inventory.select_account(self.web))
        job.inventory_revision = 1
        job.save()
        publish(job, self.bob)
        self.assertEqual(self.run_job(job).acl_account(self.web), 'ops')
        self.assertEqual(self.run_job(job, draft=True).acl_account(self.web), 'ops')
        revert_draft(inventory, ResourceRevision.objects.get(resource_id=inventory.id, version=1), self.bob)
        self.assertNotIn('default_account', inventory.definition)

    def test_inventory_alone_is_enough_for_preview_and_create(self) -> None:
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        inventory = self.inventory({'assets': [str(self.web.pk)], 'default_account': 'ops'})
        data = {'inventory': str(inventory.id), 'module': 'shell', 'type': 'adhoc'}
        preview = self.client.post(f'{TEMPLATES}preview-targets/', data, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual([h['account'] for h in preview.data['hosts']], ['ops'])
        data = {**data, 'name': 'simple', 'args': 'id', 'is_periodic': False}
        response = self.client.post(TEMPLATES, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(pk=response.data['id'])
        self.assertEqual(job.account_mode, 'inventory')
        self.assertEqual(self.run_job(job).acl_account(self.web), 'ops')
        inline = {'targets': {'default_account': 'ops', 'assets': [str(self.web.pk)]}}
        for url in (TEMPLATES, f'{TEMPLATES}preview-targets/'):
            invalid = self.client.post(url, {**data, **inline, 'inventory': None}, format='json')
            self.assertEqual(invalid.status_code, 400)
            self.assertIn('targets', invalid.data)

    def test_only_inventory_mode_uses_the_inventory_default(self) -> None:
        inventory = self.inventory({'assets': [str(self.web.pk)]})
        job = self.template(inventory=inventory, account_mode='inventory', runas='ops')
        job.assets.clear()
        publish(job, self.bob)
        self.assertIsNone(self.run_job(job).inventory.select_account(self.web))
        inventory.definition['default_account'] = 'missing'
        inventory.save()
        publish(inventory, self.bob)
        job.account_mode = 'inherit'
        job.save()
        publish(job, self.bob)
        self.assertEqual(self.web_username(self.run_job(job)), 'ops')

    def test_templates_use_published_inventory_revisions(self) -> None:
        inventory = self.inventory({'groups': [{'name': 'web', 'assets': [str(self.web.id)]}]})
        job = self.template(inventory=inventory)
        job.assets.set([])
        publish(job, self.bob)
        self.assertEqual(job.latest_revision.content['inventory'], str(inventory.id))

        # Unpublished inventory edits are left out of normal runs, used by draft runs.
        inventory.definition = clean_definition({'groups': [{'name': 'db', 'assets': [str(self.db.id)]}]})
        inventory.save()
        self.assertTrue(has_unpublished_changes(inventory))
        execution = self.run_job(job)
        self.assertEqual(execution.inventory_revision.version, 1)
        self.assertEqual([g.name for g in execution.target_plan.groups], ['web'])
        draft = self.run_job(job, draft=True)
        self.assertIsNone(draft.inventory_revision)
        self.assertEqual([g.name for g in draft.target_plan.groups], ['db'])

        publish(inventory, self.alice)
        execution = self.run_job(job)
        self.assertEqual(execution.inventory_revision.version, 2)
        self.assertEqual(execution.target_plan.asset_ids, [self.db.id])
        # A retry of the source revisions keeps inventory revision 1... of the first run.
        first = JobExecution.objects.filter(job_template=job, inventory_revision__version=1).first()
        assert first is not None
        response = self.client.post(f'{EXECUTIONS}{first.id}/retry/', {'scope': 'all'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        retry = JobExecution.objects.get(retry_of=first)
        self.assertEqual(retry.inventory_revision_id, first.inventory_revision_id)

        # Pinned revisions.
        JobTemplate.objects.filter(id=job.id).update(inventory_revision=1)
        job.refresh_from_db()
        publish(job, self.bob)
        self.assertEqual(self.run_job(job).inventory_revision.version, 1)

    def test_templates_without_groups_keep_their_content_hash(self) -> None:
        job = self.template()
        content, _stats = draft_content(job)
        self.assertNotIn('targets', content)
        self.assertNotIn('inventory', content)
        self.assertEqual(content_hash(content), job.latest_revision.content_hash)


class APITests(InventoryTestCase):
    def test_filters_freeze_visible_assets_and_group_accounts_on_save(self) -> None:
        self.use(self.alice, self.team, INVENTORY_PERMS)
        node = Node.org_root().create_child('app')
        self.web.nodes.add(node)
        self.secret.nodes.add(node)
        selector = {'labels': [str(self.prod.pk)], 'platforms': [self.platform.pk]}
        ranges = [{'kind': 'selector', 'selector': selector, 'account': 'ops', 'group': 'web'}]
        definition = {'ranges': ranges, 'nodes': [str(node.pk)], 'groups': [{'name': 'web', 'vars': {'port': 80}}]}
        legacy = self.inventory(definition)
        legacy_url = f'{INVENTORIES}{legacy.pk}/'
        editing = self.client.get(legacy_url, {'static': 'true'}).data
        self.assertEqual(editing['summary']['selectors'], 0)
        self.assertEqual(self.client.get(legacy_url).data['summary']['selectors'], 1)
        result = self.client.post(INVENTORIES, {'name': 'fixed', 'definition': definition}, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        url = f"{INVENTORIES}{result.data['id']}/"
        saved = self.client.get(url).data
        self.assertEqual(saved['definition'], editing['definition'])
        self.assertEqual(saved['definition']['groups'][0]['vars'], {'port': 80})
        self.assertEqual(saved['summary']['nodes'], 0)
        self.assertEqual(saved['summary']['selectors'], 0)
        self.assertEqual(list(saved['refs']['assets']), [str(self.web.pk)])
        self.web.nodes.remove(node)
        self.db.nodes.add(node)
        LabeledResource.objects.filter(label=self.prod).delete()
        self.label(self.db, self.prod)
        preview = self.client.get(url + 'preview/?revision=latest')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual([(h['asset_id'], h['account'], h['groups']) for h in preview.data['hosts']],
                         [(str(self.web.pk), 'ops', ['web'])])

    def test_edit_inventory_preserves_draft_targets_and_execution_accounts(self) -> None:
        web, db = str(self.web.pk), str(self.db.pk)
        inventory = self.inventory({
            'ranges': [{'kind': 'assets', 'ids': [web], 'account': 'ops', 'group': 'web'}],
            'groups': [{'name': 'web', 'vars': {'port': 80}}, {'name': 'other', 'assets': [web]}],
            'vars': {'tier': 'prod'},
        })
        url = f'{INVENTORIES}{inventory.pk}/'
        data = {'name': 'new', 'comment': 'edited', 'definition': {
            'vars': {'tier': 'stage'}, 'groups': [{'name': 'web', 'vars': {'port': 443}}],
        }}
        self.use(self.erin, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.put(url, data, format='json').status_code, 403)
        self.use(self.bob, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.options(url).status_code, 200)
        # Simulate a membership change after the editor opened.
        result = self.client.post(url + 'targets/', {'add': [{'id': db, 'account': 'ops'}]}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        inventory.refresh_from_db()
        expected = inventory.definition
        expected['vars'] = {'tier': 'stage'}
        next(g for g in expected['groups'] if g['name'] == 'web')['vars'] = {'port': 443}
        result = self.client.put(url, data, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        inventory.refresh_from_db()
        self.assertEqual(inventory.name, 'new')
        self.assertEqual(inventory.comment, 'edited')
        self.assertEqual(inventory.definition, expected)
        self.assertEqual(inventory.latest_revision.content['vars'], {'tier': 'prod'})
        for change in ({'ranges': [{'kind': 'assets', 'ids': [web], 'account': 'root'}]},
                       {'assets': [db]}, {'groups': [{'name': 'new', 'vars': {}}]},
                       {'groups': [{'name': 'web'}]}, {'groups': [{'name': 'web', 'vars': {}, 'assets': [db]}]}):
            response = self.client.patch(url, {'definition': change}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
        inventory.refresh_from_db()
        self.assertEqual(inventory.definition, expected)

    def test_edit_variables_does_not_expand_legacy_nodes_or_require_live_assets(self) -> None:
        node = Node.org_root().create_child('app')
        inventory = self.inventory({'nodes': [str(node.pk)], 'assets': [str(self.db.pk)], 'default_account': 'ops'})
        self.use(self.bob, self.team, INVENTORY_PERMS)
        self.db.delete()
        url = f'{INVENTORIES}{inventory.pk}/'
        original = inventory.definition
        result = self.client.patch(url, {'definition': {'vars': {'tier': 'test'}}}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        inventory.refresh_from_db()
        self.assertEqual(inventory.definition, {**original, 'vars': {'tier': 'test'}})

    def test_add_and_remove_targets_change_only_draft_membership(self) -> None:
        web, db = str(self.web.pk), str(self.db.pk)
        inventory = self.inventory({'ranges': [{'kind': 'assets', 'ids': [web], 'account': 'ops', 'group': 'a'}],
                                    'groups': [{'name': 'a', 'vars': {'port': 80}}, {'name': 'b', 'assets': [web]}]})
        url = f'{INVENTORIES}{inventory.pk}/targets/'
        change = {'add': [{'id': db, 'account': 'ops'}]}
        self.use(self.erin, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, change, format='json').status_code, 403)
        self.use(self.bob, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, {'remove': [web]}, format='json').status_code, 400)
        result = self.client.post(url, change, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(result.data['has_unpublished_changes'])
        self.assertEqual(result.data['summary']['assets'], 2)
        self.assertEqual(self.client.post(url, change, format='json').status_code, 400)
        result = self.client.post(url, {'remove': [web]}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        inventory.refresh_from_db()
        self.assertEqual(inventory.definition['ranges'], [{'kind': 'assets', 'ids': [db], 'account': 'ops'}])
        self.assertEqual(inventory.definition['groups'][0]['vars'], {'port': 80})
        self.assertEqual(inventory.definition['groups'][1]['assets'], [])
        self.assertEqual(inventory.latest_revision.content['ranges'][0]['ids'], [web])

    def test_regroup_only_existing_draft_members_and_keep_accounts_and_variables(self) -> None:
        web, db = str(self.web.pk), str(self.db.pk)
        inventory = self.inventory({
            'ranges': [{'kind': 'assets', 'ids': [web], 'account': 'ops', 'group': 'app', 'required': True},
                       {'kind': 'assets', 'ids': [db], 'account': 'ops'}],
            'groups': [{'name': 'app', 'vars': {'port': 80}}],
        })
        url = f'{INVENTORIES}{inventory.pk}/targets/'
        before = [{'name': 'app', 'assets': [web]}]
        groups = [{'original': 'app', 'name': 'web', 'assets': [web]},
                  {'name': 'prod', 'assets': [web, db]}]
        data = {'groups': groups, 'previous_groups': before}
        self.use(self.erin, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').status_code, 403)
        self.use(self.bob, self.team, INVENTORY_PERMS)
        for invalid in [{'groups': [{'name': 'x', 'assets': [str(self.secret.pk)]}]},
                        {'groups': [{'name': 'all', 'assets': [web]}]}, {'previous_groups': []},
                        {'remove': [db]}, {'groups': [groups[0], groups[0]]}]:
            self.assertEqual(self.client.post(url, {**data, **invalid}, format='json').status_code, 400)
        result = self.client.post(url, data, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        inventory.refresh_from_db()
        self.assertEqual(inventory.definition['groups'][1]['vars'], {'port': 80})
        self.assertEqual(inventory.definition['groups'][0]['assets'], sorted([web, db]))
        self.assertEqual(inventory.latest_revision.content['ranges'][0]['group'], 'app')
        self.assertEqual(self.client.post(url, data, format='json').status_code, 400)
        result = self.client.post(url, {'previous_groups': groups, 'groups': []}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['definition']['ranges'], [
            {'kind': 'assets', 'ids': [web], 'account': 'ops', 'required': True},
            {'kind': 'assets', 'ids': [db], 'account': 'ops'},
        ])

    def test_remove_deleted_asset_by_id_from_a_draft(self) -> None:
        web, db = str(self.web.pk), str(self.db.pk)
        inventory = self.inventory({'ranges': [{'kind': 'assets', 'ids': [web, db], 'account': 'ops'}]})
        self.use(self.bob, self.team, INVENTORY_PERMS)
        self.db.delete()
        result = self.client.post(f'{INVENTORIES}{inventory.pk}/targets/', {'remove': [db]}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['definition']['ranges'][0]['ids'], [web])

    def test_resolve_labels_uses_all_tags_and_only_active_granted_assets(self) -> None:
        self.use(self.bob, self.team, INVENTORY_PERMS)
        url = INVENTORIES + 'resolve-labels/'
        extra = Label.objects.create(name='type', value='web', org_id=self.org.id)
        self.label(self.db, self.prod)
        self.label(self.web, extra)
        self.label(self.secret, extra)
        data = {'labels': [str(self.prod.pk), str(extra.pk)]}
        self.assertEqual([a['id'] for a in self.client.post(url, data, format='json').data['assets']], [str(self.web.pk)])
        Asset.objects.filter(pk=self.web.pk).update(is_active=False)
        self.assertEqual(self.client.post(url, data, format='json').data['assets'], [])

    def test_match_accounts_only_uses_granted_usernames_and_never_changes_saved_rows(self) -> None:
        web, db = str(self.web.pk), str(self.db.pk)
        url = INVENTORIES + 'match-accounts/'
        data = {'assets': [web, db, str(self.secret.pk)], 'accounts': ['root', 'ops']}
        self.use(self.erin, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').status_code, 403)
        self.use(self.bob, self.team, INVENTORY_PERMS)
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).update(accounts=['@ALL'])
        result = self.client.post(url, data, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['accounts'], {web: 'root', db: 'ops', str(self.secret.pk): ''})
        data['accounts'] = ['root']
        self.assertEqual(self.client.post(url, data, format='json').data['accounts'][db], '')
        rows = [{'kind': 'assets', 'ids': [pk], 'account': result.data['accounts'][pk]} for pk in (web, db)]
        definition = {'ranges': rows, 'default_account': ['ops', 'root']}
        created = self.client.post(INVENTORIES, {'name': 'fixed', 'definition': definition}, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        saved = self.client.get(f"{INVENTORIES}{created.data['id']}/?static=true")
        self.assertEqual(saved.data['definition']['ranges'], rows)
        self.use(self.bob, Workspace.objects.get_or_create_personal(self.bob), INVENTORY_PERMS)
        data['accounts'] = ['root', 'ops']
        self.assertEqual(self.client.post(url, data, format='json').data['accounts'][web], 'ops')

    def test_account_fallback_is_explicit_ordered_and_scoped_to_the_asset(self) -> None:
        web, db, hidden = (str(asset.pk) for asset in (self.web, self.db, self.secret))
        url = INVENTORIES + 'match-accounts/'
        self.use(self.bob, self.team, INVENTORY_PERMS)
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).update(accounts=['@ALL'])
        with tmp_to_org(self.org):
            Account.objects.filter(asset=self.web, username='root').update(privileged=True)
            Account.objects.filter(username='ops').update(privileged=False)
            Account.objects.create(asset=self.web, name='nonpriv', username='deploy', privileged=False)
            Account.objects.create(asset=self.web, name='disabled', username='admin', privileged=True, is_active=False)
        data = {'assets': [web, db, hidden], 'accounts': [], 'fallback': 'first_privileged'}
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['accounts'], {web: 'root', db: '', hidden: ''})
        data['accounts'] = ['ops']
        self.assertEqual(self.client.post(url, data, format='json').data['accounts'][web], 'ops')
        data.update(accounts=['missing'], fallback='first_available')
        accounts = self.client.post(url, data, format='json').data['accounts']
        self.assertEqual(accounts, {web: 'deploy', db: 'ops', hidden: ''})
        self.use(self.bob, Workspace.objects.get_or_create_personal(self.bob), INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').data['accounts'][web], 'ops')
        data['fallback'] = 'first_privileged'
        self.assertEqual(self.client.post(url, data, format='json').data['accounts'][web], '')
        with tmp_to_org(self.org):
            self.permit(self.bob, [self.web], ['root'])
            Account.objects.filter(asset=self.db, username='root').update(privileged=True)
        matched = self.client.post(url, data, format='json').data['accounts']
        self.assertEqual(matched, {web: 'root', db: '', hidden: ''})
        data['fallback'] = 'unknown'
        self.assertEqual(self.client.post(url, data, format='json').status_code, 400)

    def test_account_options_are_scoped_to_one_active_asset_and_workspace(self) -> None:
        url = INVENTORIES + 'account-options/'
        data = {'asset': str(self.web.pk)}
        self.use(self.erin, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').status_code, 403)
        self.use(self.bob, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 400)
        self.assertEqual(self.client.post(url, data, format='json').data, {'accounts': ['ops']})
        hidden = {'asset': str(self.secret.pk)}
        self.assertEqual(self.client.post(url, hidden, format='json').data, {'accounts': []})
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).update(accounts=['@ALL'])
        names = [f'deploy{i}' for i in range(11)]
        with tmp_to_org(self.org):
            for name in names:
                Account.objects.create(asset=self.web, name=name, username=name)
            Account.objects.filter(asset=self.web, username='root').update(is_active=False)
        self.assertEqual(self.client.post(url, data, format='json').data, {'accounts': sorted(names + ['ops'])})
        self.use(self.bob, Workspace.objects.get_or_create_personal(self.bob), INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').data, {'accounts': ['ops']})
        Asset.objects.filter(pk=self.web.pk).update(is_active=False)
        self.assertEqual(self.client.post(url, data, format='json').data, {'accounts': []})

    def test_check_accounts_returns_only_unavailable_ids_without_fallback(self) -> None:
        web, db, secret = (str(asset.pk) for asset in (self.web, self.db, self.secret))
        url = INVENTORIES + 'check-accounts/'
        data = {'targets': [{'id': web, 'account': 'ops'}, {'id': db, 'account': 'root'},
                            {'id': secret, 'account': 'ops'}]}
        self.use(self.erin, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').status_code, 403)
        self.use(self.bob, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').data, {'unavailable': [db, secret]})
        self.use(self.bob, Workspace.objects.get_or_create_personal(self.bob), INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').data, {'unavailable': [db, secret]})
        Asset.objects.filter(pk=self.web.pk).update(is_active=False)
        self.assertEqual(self.client.post(url, data, format='json').data, {'unavailable': [web, db, secret]})

    def test_inventory_save_requires_one_account_per_asset(self) -> None:
        self.use(self.bob, self.team, INVENTORY_PERMS)
        web, db = str(self.web.pk), str(self.db.pk)
        row = {'kind': 'assets', 'ids': [web], 'account': 'ops'}
        for definition in (
            {'ranges': [row], 'groups': [{'name': 'unmatched', 'assets': [db]}]},
            {'ranges': [row, {**row, 'account': 'root'}]},
            {'assets': [db], 'default_account': ['missing', 'unknown']},
        ):
            response = self.client.post(INVENTORIES, {'name': 'invalid', 'definition': definition}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('definition', response.data)

    def test_resolve_nodes_returns_unique_active_assets_in_scope(self) -> None:
        url = INVENTORIES + 'resolve-nodes/'
        parent = Node.org_root().create_child('prod')
        child = parent.create_child('web')
        for asset in (self.web, self.db, self.secret):
            asset.nodes.add(child)
        self.web.nodes.add(parent)
        data = {'nodes': [str(parent.pk), str(child.pk)]}
        self.use(self.erin, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').status_code, 403)

        self.use(self.bob, self.team, INVENTORY_PERMS)
        response = self.client.post(url, {'nodes': [str(parent.pk)]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertCountEqual([a['id'] for a in response.data['assets']], [str(self.web.pk), str(self.db.pk)])
        Asset.objects.filter(pk=self.db.pk).update(is_active=False)
        expected = [{'id': str(self.web.pk), 'name': self.web.name, 'address': self.web.address}]
        self.assertEqual(self.client.post(url, data, format='json').data['assets'], expected)
        for nodes in ([], [str(uuid.uuid4())], ['invalid']):
            self.assertEqual(self.client.post(url, {'nodes': nodes}, format='json').status_code, 400)

        self.use(self.bob, Workspace.objects.get_or_create_personal(self.bob), INVENTORY_PERMS)
        self.assertEqual(self.client.post(url, data, format='json').data['assets'], expected)
        self.web.nodes.remove(parent, child)
        self.assertEqual(self.client.post(url, data, format='json').data['assets'], [])

    def test_pool_picker_combines_nodes_and_tags_with_workspace_grants(self) -> None:
        self.use(self.bob, self.team)
        parent = Node.org_root().create_child('prod')
        child = parent.create_child('web')
        for asset in (self.web, self.secret):
            asset.nodes.add(child)
        url = '/api/v1/workspaces/pool-assets/'
        params = {'node_id': str(parent.pk), 'all': 'true'}
        self.assertEqual([row['name'] for row in self.client.get(url, params).data], [self.web.name])
        self.label(self.db, self.prod)
        params['labels'] = str(self.prod.pk)
        self.assertEqual([row['name'] for row in self.client.get(url, params).data], [self.web.name])
        Asset.objects.filter(pk=self.web.pk).update(is_active=False)
        self.assertEqual(self.client.get(url, params).data, [])

    def test_only_active_assets_can_be_added(self) -> None:
        self.use(self.bob, self.team, INVENTORY_PERMS)
        Asset.objects.filter(pk=self.web.pk).update(is_active=False)
        definition = {'ranges': [{'kind': 'assets', 'ids': [str(self.web.pk)], 'account': 'ops'}]}
        result = self.client.post(INVENTORIES, {'name': 'inactive', 'definition': definition}, format='json')
        self.assertEqual(result.status_code, 400)
        self.assertIn('targets', result.data['definition'])

    def test_inventory_api_previews_and_deletion(self) -> None:
        self.use(self.erin, self.team, INVENTORY_PERMS)
        definition = {'assets': [str(self.secret.id)], 'default_account': 'ops',
                      'groups': [{'name': 'prod', 'selector': {'labels': [str(self.prod.id)]}, 'vars': {'tier': 'a'}}]}
        self.assertEqual(self.client.post(INVENTORIES, {'name': 'x', 'definition': definition},
                                          format='json').status_code, 403)

        self.use(self.bob, self.team, INVENTORY_PERMS)
        response = self.client.post(INVENTORIES, {'name': 'prod', 'definition': definition}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        inventory = Inventory.objects.get(id=response.data['id'])
        self.assertEqual(inventory.workspace, self.team)
        self.assertEqual(inventory.latest_revision.version, 1)
        response = self.client.post(INVENTORIES, {'name': 'bad', 'definition': {'groups': [{'name': 'all'}]}},
                                    format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('groups.0.name', response.data['definition'])

        response = self.client.get(f'{INVENTORIES}{inventory.id}/')
        self.assertFalse(response.data['refs']['labels'])
        self.assertEqual(response.data['summary']['groups'], 1)

        self.use(self.erin, self.team, INVENTORY_PERMS)
        response = self.client.get(f'{INVENTORIES}{inventory.id}/preview/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([h['name'] for h in response.data['hosts']], ['pool-web'])
        self.assertEqual(response.data['hosts'][0]['groups'], ['prod'])
        self.assertEqual([(h['name'], h['error']) for h in response.data['excluded']], [('pool-secret', POOL_ERROR)])
        self.assertEqual(response.data['groups'], [{'name': 'prod', 'hosts': 1, 'excluded': 0, 'vars': ['jms_tier']}])
        # Unsaved definitions need the edit role.
        response = self.client.post(f'{INVENTORIES}preview/', {'definition': definition}, format='json')
        self.assertEqual(response.status_code, 403)

        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        response = self.client.post(f'{INVENTORIES}preview/', {'definition': definition}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['runnable'], 1)

        # Templates: an inventory or inline targets, of the same workspace.
        data = {'name': 'ping', 'type': 'adhoc', 'module': 'shell', 'args': 'id', 'runas': 'ops',
                'runas_policy': 'skip', 'inventory': str(inventory.id), 'assets': [str(self.web.id)], 'is_periodic': False}
        response = self.client.post(TEMPLATES, data, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('inventory', response.data)
        data['assets'] = []
        response = self.client.post(TEMPLATES, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual(job.inventory, inventory)
        self.assertEqual(job.latest_revision.content['inventory'], str(inventory.id))
        response = self.client.get(f'{TEMPLATES}{job.id}/preview-targets/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['runnable'], 1)

        personal = Workspace.objects.get_or_create_personal(self.bob)
        mine = self.inventory({'assets': [str(self.web.id)]}, name='mine', workspace=personal)
        response = self.client.patch(f'{TEMPLATES}{job.id}/', {'inventory': str(mine.id)}, format='json')
        self.assertEqual(response.status_code, 400)

        # Inline targets with groups.
        targets = {'assets': [str(self.db.id)], 'groups': [{'name': 'web', 'assets': [str(self.web.id)]}],
                   'vars': {'region': 'cn'}}
        response = self.client.patch(f'{TEMPLATES}{job.id}/', {'inventory': None, 'targets': targets}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        job.refresh_from_db()
        self.assertIsNone(job.inventory)
        self.assertEqual(list(job.assets.all()), [self.db])
        self.assertEqual(job.target_groups[0]['name'], 'web')
        self.assertEqual(response.data['targets']['vars'], {'region': 'cn'})
        response = self.client.post(f'{TEMPLATES}preview-targets/', {'targets': targets}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['runnable'], 2)
        self.assertEqual(response.data['ungrouped'], 1)

        # Bound inventories cannot be deleted.
        self.client.patch(f'{TEMPLATES}{job.id}/', {'inventory': str(inventory.id), 'targets': {}}, format='json')
        self.assertEqual(self.client.delete(f'{INVENTORIES}{inventory.id}/').status_code, 400)
        # Deleting the workspace takes everything with it.
        self.team.delete()
        self.assertFalse(Inventory.objects.filter(id=inventory.id).exists())

    def test_revert_draft_restores_definitions(self) -> None:
        inventory = self.inventory({'assets': [str(self.web.id)]})
        inventory.definition = clean_definition({'assets': [str(self.db.id)]})
        inventory.save()
        revert_draft(inventory, ResourceRevision.objects.get(resource_id=inventory.id, version=1), self.alice)
        inventory.refresh_from_db()
        self.assertEqual(inventory.definition['assets'], [str(self.web.id)])
        self.assertFalse(has_unpublished_changes(inventory))

    def test_quick_runs_have_plain_targets(self) -> None:
        inventory = self.inventory({'assets': [str(self.web.id)]})
        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.post(TEMPLATES, {
            'instant': True, 'type': Types.adhoc, 'module': 'shell', 'args': 'id', 'runas': 'ops',
            'runas_policy': 'skip', 'inventory': str(inventory.id), 'is_periodic': False,
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('targets', response.data)

    def test_quick_account_picker_and_preflight_use_action_grants_without_inventory_access(self) -> None:
        web, db, hidden = (str(asset.pk) for asset in (self.web, self.db, self.secret))
        picker, preview = '/api/v1/ops/quick-accounts/', '/api/v1/ops/quick-targets/'
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).update(
            accounts=['@ALL'], actions=WorkspaceAssetAction.execute | WorkspaceAssetAction.upload)
        Account.objects.filter(asset=self.web, username='root').update(privileged=True)
        data = {'assets': [web, db, hidden], 'accounts': ['root', 'ops'], 'action': 'execute'}
        self.use(self.erin, self.team, JOB_PERMS)
        self.assertEqual(self.client.post(picker, data, format='json').status_code, 403)
        self.use(self.dave, self.team, JOB_PERMS)
        self.assertEqual(self.client.post(picker, data, format='json').status_code, 403)
        self.team.settings = {'ops': {'allow_operator_quick_run': True}}
        self.team.save()
        result = self.client.post(picker, data, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['accounts'], {web: 'root', db: 'ops', hidden: ''})
        self.assertNotIn(hidden, result.data['refs'])
        data.update(action='upload', accounts=[], fallback='first_privileged')
        result = self.client.post(picker, data, format='json')
        self.assertEqual(result.data['accounts'], {web: 'root', db: '', hidden: ''})
        self.assertEqual(result.data['options'], {web: ['ops', 'root']})
        check = {'targets': [{'id': web, 'account': 'root'}, {'id': db, 'account': 'ops'}],
                 'action': 'upload', 'module': 'shell'}
        result = self.client.post(preview, check, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual([host['account'] for host in result.data['runnable']], ['root'])
        self.assertEqual([str(host['id']) for host in result.data['error']], [db])
        check['action'] = 'execute'
        self.assertCountEqual([h['account'] for h in self.client.post(preview, check, format='json').data['runnable']],
                              ['ops', 'root'])
        check['targets'][1]['account'] = 'root'
        result = self.client.post(preview, check, format='json')
        self.assertEqual([str(host['id']) for host in result.data['error']], [db])
        self.assertFalse(JobTemplate.objects.exists())

    def test_personal_quick_account_order_filters_each_action_before_matching(self) -> None:
        web = str(self.web.pk)
        self.use(self.bob, perms=JOB_PERMS)
        with tmp_to_org(self.org):
            self.permit(self.bob, [self.web], ['root'], ActionChoices.upload)
        data = {'action': 'upload', 'accounts': ['ops', 'root'], 'assets': [web]}
        url = '/api/v1/ops/quick-accounts/'
        result = self.client.post(url, data, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['accounts'], {web: 'root'})
        self.assertEqual(result.data['options'], {web: ['root']})
        data['action'] = 'execute'
        self.assertEqual(self.client.post(url, data, format='json').data['options'], {web: ['ops']})

    def test_quick_targets_use_published_accounts_and_action_permissions(self) -> None:
        web, db = str(self.web.id), str(self.db.id)
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.db).update(
            accounts=['root'], actions=WorkspaceAssetAction.execute | WorkspaceAssetAction.upload)
        inventory = self.inventory({
            'default_account': 'ops', 'assets': [web],
            'ranges': [{'kind': 'assets', 'ids': [db], 'account': 'root'}],
        })
        inventory.definition = {}
        inventory.save()
        url = f'{INVENTORIES}{inventory.id}/quick-targets/'
        self.use(self.erin, self.team, INVENTORY_PERMS)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.use(self.bob, perms=INVENTORY_PERMS)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        result = self.client.get(url)
        self.assertEqual(result.status_code, 200, result.data)
        accounts = {str(h['id']): h['account'] for h in result.data['runnable']}
        self.assertEqual(accounts, {web: 'ops', db: 'root'}, result.data)
        result = self.client.get(url, {'action': 'upload'})
        self.assertEqual([str(h['id']) for h in result.data['runnable']], [db], result.data)
        self.assertEqual([str(h['id']) for h in result.data['error']], [web])
        self.assertFalse(JobTemplate.objects.exists())

    def test_quick_inventory_selectors_follow_upload_grants_and_skip_inactive_assets(self) -> None:
        self.use(self.bob, self.team, INVENTORY_PERMS + JOB_PERMS)
        WorkspaceAssetGrant.objects.filter(workspace=self.team, asset=self.web).update(
            actions=WorkspaceAssetAction.upload)
        inventory = self.inventory({
            'default_account': 'ops', 'assets': [str(self.db.id)],
            'ranges': [{'kind': 'labels', 'ids': [str(self.prod.id)]}],
        })
        Asset.objects.filter(pk=self.db.id).update(is_active=False)
        url = f'{INVENTORIES}{inventory.id}/quick-targets/'
        command = self.client.get(url)
        self.assertEqual(command.data['runnable'], [])
        self.assertEqual([str(h['id']) for h in command.data['error']], [str(self.db.id)])
        upload = self.client.get(url, {'action': 'upload'})
        self.assertEqual([str(h['id']) for h in upload.data['runnable']], [str(self.web.id)])

    def test_quick_runs_freeze_exact_accounts_for_confirmed_assets(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        web, db = str(self.web.id), str(self.db.id)
        rules = [{'kind': 'assets', 'ids': [web], 'account': 'ops'},
                 {'kind': 'assets', 'ids': [db], 'account': 'root'}]
        data = {'type': Types.adhoc, 'module': 'shell', 'args': 'id', 'instant': True,
                'is_periodic': False, 'assets': [web, db], 'account_mode': 'custom'}
        for invalid in (rules[:1], rules + rules[:1], [{**rules[0], 'kind': 'labels'}, rules[1]]):
            result = self.client.post(TEMPLATES, {**data, 'account_overrides': invalid}, format='json')
            self.assertEqual(result.status_code, 400, result.data)
        for job_type in (Types.adhoc, Types.upload_file):
            result = self.client.post(TEMPLATES, {
                **data, 'instant': job_type == Types.adhoc, 'type': job_type, 'account_overrides': rules,
            }, format='json')
            self.assertEqual(result.status_code, 201, result.data)
            job = JobTemplate.objects.get(type=job_type)
            self.assertEqual(job.runas, '')
            self.assertEqual(job.get_target_plan().accounts, {web: 'ops', db: 'root'})
            # 'ops' is granted on db, but must never replace the requested 'root'.
            self.assertIsNone(job.inventory_builder.select_account(self.db))
