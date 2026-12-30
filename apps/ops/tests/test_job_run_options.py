import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import ValidationError

from ops.ansible.runner import AdHocRunner, PlaybookRunner
from ops.const import Types
from ops.models import JobTemplate, JobExecution
from ops.run_options import (
    apply_inventory_limit, clean_run_options, limit_inventory_data, merge_run_options, runner_kwargs,
)
from ops.serializers.job import JobExecutionSerializer, JobTemplateSerializer
from workspaces.models import WorkspaceAssetGrant
from .test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase


class RunOptionsValidationTests(SimpleTestCase):
    def test_confirmed_inventory_rejects_a_replaced_account_or_changed_address(self) -> None:
        expected = {'name': 'web', 'address': '192.0.2.1', 'account_id': 'original', 'groups': []}
        for address, account in [('192.0.2.2', 'original'), ('192.0.2.1', 'new')]:
            data = {'all': {'hosts': {'web': {
                'jms_asset': {'id': 'one', 'address': address}, 'jms_account': {'id': account},
            }}}}
            with self.subTest(address=address, account=account), self.assertRaises(ValueError):
                limit_inventory_data(data, [], confirmed={'one': expected})

    def test_options_are_reduced_to_what_applies_to_the_job_type(self) -> None:
        options = {
            'forks': 10, 'check': True, 'diff': False, 'tags': ['deploy', 'deploy'], 'skip_tags': [],
            'limit': [' web-* ', '', 'web-*'], 'verbosity': 0,
        }
        self.assertEqual(clean_run_options(options, Types.playbook), {
            'forks': 10, 'check': True, 'tags': ['deploy'], 'limit': ['web-*'],
        })
        # Ad hoc commands have no tags; file uploads take no options at all.
        self.assertEqual(clean_run_options(options, Types.adhoc), {
            'forks': 10, 'check': True, 'limit': ['web-*'],
        })
        self.assertEqual(clean_run_options(options, Types.upload_file), {})

    def test_out_of_range_and_unsafe_values_are_rejected(self) -> None:
        for options in [
            {'forks': 0}, {'forks': 101}, {'verbosity': 5}, {'verbosity': -1},
            {'tags': ['a,b']}, {'tags': ['a b']}, {'skip_tags': ['$(id)']}, {'tags': 'deploy'},
            {'limit': ['x' * 256]}, {'check': 'maybe'},
        ]:
            with self.subTest(options=options), self.assertRaises(ValidationError):
                clean_run_options(options, Types.playbook)

    def test_run_time_overrides_replace_only_the_keys_given(self) -> None:
        defaults = {'forks': 20, 'tags': ['deploy'], 'check': True}
        self.assertEqual(merge_run_options(defaults, {'check': False, 'limit': ['db-1']}, Types.playbook), {
            'forks': 20, 'tags': ['deploy'], 'limit': ['db-1'],
        })
        self.assertEqual(merge_run_options(defaults, {'tags': []}, Types.playbook), {'forks': 20, 'check': True})
        self.assertEqual(merge_run_options(defaults, None, Types.playbook), defaults)

    def test_serializer_fields_keep_only_the_keys_given(self) -> None:
        field = JobExecutionSerializer().fields['run_options']
        self.assertEqual(field.run_validation({'check': False}), {'check': False})
        self.assertEqual(field.run_validation(None), {})
        for value in ['--check', ['--check'], 1]:
            with self.assertRaises(ValidationError):
                field.run_validation(value)
        with self.assertRaises(ValidationError):
            JobTemplateSerializer().fields['run_options'].run_validation({'forks': 'many'})


class RunnerArgumentTests(SimpleTestCase):
    def test_options_become_validated_runner_arguments(self) -> None:
        options = {'forks': 8, 'check': True, 'diff': True, 'tags': ['a', 'b'], 'skip_tags': ['slow'],
                   'limit': ['web-*'], 'verbosity': 3}
        self.assertEqual(runner_kwargs(options, Types.playbook), {
            'forks': 8, 'tags': 'a,b', 'skip_tags': 'slow', 'cmdline': '--check --diff',
        })
        # Limit narrows the inventory and verbosity uses the existing plumbing; neither is a CLI string.
        self.assertEqual(runner_kwargs(options, Types.adhoc), {'forks': 8, 'cmdline': '--check --diff'})
        self.assertEqual(runner_kwargs({}, Types.playbook), {})

    def test_adhoc_runner_passes_the_arguments_to_ansible_runner(self) -> None:
        with TemporaryDirectory() as root, \
                patch('ops.ansible.runner.interface') as interface, \
                patch('ops.ansible.runner.prepare_isolated_ansible_runtime', return_value={}), \
                patch('ops.ansible.runner.stage_inventory_for_docker', return_value='hosts'):
            runner = AdHocRunner('hosts', 'shell', 'shell', module_args='uptime', project_dir=root,
                                 run_kwargs={'forks': 3, 'cmdline': '--check'})
            runner.run(verbosity=2)
        kwargs = interface.run.call_args.kwargs
        self.assertEqual((kwargs['forks'], kwargs['cmdline'], kwargs['verbosity']), (3, '--check', 2))

    def test_playbook_runner_passes_the_arguments_to_ansible_runner(self) -> None:
        with TemporaryDirectory() as root:
            source = Path(root) / 'source'
            source.mkdir()
            (source / 'main.yml').write_text('- hosts: all\n  tasks: []\n')
            with patch('ops.ansible.runner.interface') as interface, \
                    patch('ops.ansible.runner.prepare_isolated_ansible_runtime', return_value={}), \
                    patch('ops.ansible.runner.stage_inventory_for_docker', return_value='hosts'):
                runner = PlaybookRunner('hosts', str(source / 'main.yml'), str(Path(root) / 'job'),
                                        run_kwargs={'tags': 'deploy', 'cmdline': '--diff'})
                runner.isolate = False
                runner.run()
        kwargs = interface.run.call_args.kwargs
        self.assertEqual((kwargs['tags'], kwargs['cmdline']), ('deploy', '--diff'))


class InventoryLimitTests(SimpleTestCase):
    inventory = {'all': {'hosts': {
        'web-1': {'ansible_host': '10.0.0.1', 'jms_asset': {'name': 'web-1', 'address': '10.0.0.1'}},
        'Web_2': {'ansible_host': '10.0.0.2', 'jms_asset': {'name': 'Web 2', 'address': '10.0.0.2'}},
        'db:1,!x': {'ansible_host': '10.0.1.1', 'jms_asset': {'name': 'db:1,!x', 'address': '10.0.1.1'}},
    }}}

    def hosts(self, patterns: list[str]) -> list[str]:
        limited, _dropped = limit_inventory_data(self.inventory, patterns)
        return sorted(limited['all']['hosts'])

    def test_patterns_match_host_names_asset_names_and_addresses(self) -> None:
        self.assertEqual(self.hosts(['web*']), ['Web_2', 'web-1'])
        self.assertEqual(self.hosts(['web 2']), ['Web_2'])
        self.assertEqual(self.hosts(['10.0.1.*']), ['db:1,!x'])
        # Ansible pattern syntax in names is matched literally, never interpreted.
        self.assertEqual(self.hosts(['db:1,!x']), ['db:1,!x'])
        self.assertEqual(self.hosts(['all']), [])

    def test_limit_rewrites_the_inventory_and_refuses_an_empty_one(self) -> None:
        with TemporaryDirectory() as root:
            path = Path(root) / 'hosts'
            path.write_text(json.dumps(self.inventory))
            self.assertEqual(sorted(apply_inventory_limit(str(path), ['web-1'])), ['Web_2', 'db:1,!x'])
            self.assertEqual(list(json.loads(path.read_text())['all']['hosts']), ['web-1'])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                apply_inventory_limit(str(path), ['nothing'])


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class RunOptionsAPITests(WorkspaceScopeTestCase):
    url = '/api/v1/ops/job-templates/'
    executions_url = '/api/v1/ops/job-executions/'

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch('ops.api.job.run_ops_job_execution'))
        WorkspaceAssetGrant.objects.create(workspace=self.team, asset=self.web, accounts=['ops'])

    def test_jobs_keep_defaults_and_runs_record_their_overrides(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        data = {
            'name': 'uptime', 'type': 'adhoc', 'module': 'shell', 'args': 'uptime',
            'assets': [str(self.web.id)], 'runas': 'ops', 'runas_policy': 'skip', 'is_periodic': False,
            'run_options': {'forks': 4, 'tags': ['ignored'], 'check': True},
        }
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        job = JobTemplate.objects.get(id=response.data['id'])
        self.assertEqual(job.run_options, {'forks': 4, 'check': True})
        self.assertEqual(response.data['run_options'], {'forks': 4, 'check': True})

        response = self.client.post(self.executions_url, {
            'job': str(job.id), 'run_options': {'check': False, 'limit': ['web*']},
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        execution = JobExecution.objects.get(job_template=job)
        self.assertEqual(execution.run_options, {'forks': 4, 'limit': ['web*']})

        response = self.client.post(self.url, {**data, 'name': 'bad', 'run_options': {'forks': 1000}},
                                    format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('run_options', response.data)

    def test_scheduled_and_saved_runs_use_the_job_defaults(self) -> None:
        job = self.make_job(self.bob, self.team, run_options={'diff': True, 'verbosity': 2})
        execution = job.create_execution(creator=self.bob)
        self.assertEqual(execution.run_options, {'diff': True, 'verbosity': 2})
        self.assertEqual(execution.effective_run_options, {'diff': True, 'verbosity': 2})
