import json
import os
import tempfile
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings

from assets.models import Asset, Node, Platform, PlatformAutomation, Protocol
from labels.models import Label, LabeledResource
from ops.const import Types
from ops.credentials import set_template_bindings
from ops.models import Inventory, JobExecution, JobExecutionHost, JobTemplate, ResourceRevision, Script, Variable, VariableSet
from ops.revisions import (
    content_hash, diff_revisions, draft_content, has_unpublished_changes, publish, revert_draft,
)
from ops.run_options import limit_inventory_data
from ops.ansible.host_events import exact_host_patterns
from ops.targets import (
    TargetError, canonical_definition, clean_definition, evaluate_targets, normalize_definition, structure_inventory,
)
from ops.tests.test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase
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

    def test_migration_canonicalizes_and_rehashes(self) -> None:
        import importlib
        from django.apps import apps as global_apps
        migration = importlib.import_module('ops.migrations.0032_canonical_target_definitions')
        inventory = self.inventory({
            'groups': [{'name': 'web', 'assets': [str(self.web.id)]}, {'name': 'db', 'assets': [str(self.db.id)]}],
        })
        # Stored before canonical group order: user order, hashed so.
        legacy = json.loads(json.dumps(inventory.definition))
        legacy['groups'].reverse()
        revision = inventory.latest_revision
        content = dict(revision.content, groups=legacy['groups'])
        ResourceRevision.objects.filter(id=revision.id).update(content=content, content_hash=content_hash(content))
        Inventory.objects.filter(id=inventory.id).update(definition=legacy)
        migration.canonicalize(global_apps, None)
        inventory.refresh_from_db()
        revision.refresh_from_db()
        self.assertEqual([g['name'] for g in inventory.definition['groups']], ['db', 'web'])
        self.assertEqual([g['name'] for g in revision.content['groups']], ['db', 'web'])
        self.assertEqual(revision.content_hash, content_hash(revision.content))
        self.assertFalse(has_unpublished_changes(inventory))

class EvaluationTests(InventoryTestCase):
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

    def write_inventory(self, execution: JobExecution) -> dict:
        path = os.path.join(self.data_dir, 'hosts.json')
        execution.inventory.write_to_file(path)
        from ops.models.job import structure_inventory_file
        structure_inventory_file(path, execution.target_plan, execution.run_bindings.variables)
        with open(path) as f:
            return json.load(f)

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
        self.assertEqual(execution.inventory.select_account(self.web).username, 'ops')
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
        self.assertEqual(execution.inventory.select_account(self.web).username, 'ops')
        revert_draft(job, version, self.bob)
        job.refresh_from_db()
        self.assertEqual(job.account_mode, 'custom')
        self.assertEqual(job.account_overrides, version.content['account_overrides'])
        self.assertEqual(job.target_ranges, ranges)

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
        job = self.template(args='echo {{ jms_region }} {{ jms_port }}')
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
        self.assertEqual(execution.rendered_args, 'echo target 8080')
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
        self.assertEqual(execution.rendered_args, 'echo target 3306')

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
    def test_inventory_api_previews_and_deletion(self) -> None:
        self.use(self.erin, self.team, INVENTORY_PERMS)
        definition = {'assets': [str(self.secret.id)],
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
        self.assertEqual(response.data['refs']['labels'][str(self.prod.id)]['name'], 'env:prod')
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
