import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase, override_settings

from ops.const import Types
from ops.credentials import (
    BindingError, DENIED_ENV_NAMES, check_binding_var_name, check_env_name, clean_credential_inputs,
    clean_injectors, resolve_bindings,
)
from ops.library import publish_library_item
from ops.models import Credential, Inventory, JobExecution, JobTemplate, Script, Variable, VariableSet
from ops.parameters import SECRET_MASK, SecretMasker
from ops.revisions import has_unpublished_changes, publish, revert_draft
from ops.targets import structure_inventory
from ops.tests.test_workspace_scope import ADHOC_PERMS, JOB_PERMS, WorkspaceScopeTestCase
from workspaces.models import Workspace

CREDENTIAL_PERMS = ('ops.view_credential', 'ops.add_credential', 'ops.change_credential', 'ops.delete_credential')
VARIABLE_SET_PERMS = (
    'ops.view_variableset', 'ops.add_variableset', 'ops.change_variableset', 'ops.delete_variableset',
)
ALL_PERMS = CREDENTIAL_PERMS + VARIABLE_SET_PERMS + JOB_PERMS + ADHOC_PERMS
CREDENTIALS = '/api/v1/ops/credentials/'
VARIABLE_SETS = '/api/v1/ops/variable-sets/'
TEMPLATES = '/api/v1/ops/job-templates/'
EXECUTIONS = '/api/v1/ops/job-executions/'
SSH_KEY = '-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ\nAAAAMwAAAAtzc2gtZW\n' \
          '-----END OPENSSH PRIVATE KEY-----'


class CredentialTestCase(WorkspaceScopeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.data_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=self.data_dir, SECURITY_COMMAND_EXECUTION=True))
        self.enterContext(patch('ops.api.job.run_ops_job_execution'))

    def credential(self, name='api', kind='generic', inputs=None, injectors=None, workspace=None) -> Credential:
        return Credential.objects.create(
            name=name, kind=kind, inputs=inputs if inputs is not None else {'token': 'tok-secret-1'},
            injectors=injectors if injectors is not None else {'env': {'API_TOKEN': 'token'}},
            workspace=workspace or self.team, creator=self.alice,
        )

    def variable_set(self, name='base', variables=None, secrets=None, workspace=None) -> VariableSet:
        return VariableSet.objects.create(
            name=name, workspace=workspace or self.team, creator=self.alice,
            variables=variables if variables is not None else [
                {'name': 'region', 'value': 'eu', 'secret': False},
                {'name': 'db_password', 'value': '', 'secret': True},
            ],
            secret_values=secrets if secrets is not None else {'db_password': 'vs-secret-pw'},
        )

    def bind(self, job: JobTemplate, variable_sets=(), credentials=()) -> None:
        from ops.credentials import set_template_bindings
        set_template_bindings(job, list(variable_sets), list(credentials))


class EncryptionAndAPITests(CredentialTestCase):
    def test_inputs_and_secret_values_are_encrypted_at_rest(self) -> None:
        credential = self.credential()
        variable_set = self.variable_set()
        with connection.cursor() as cursor:
            cursor.execute('SELECT inputs FROM ops_credential WHERE id = %s', [credential.id.hex])
            raw_inputs = cursor.fetchone()[0]
            cursor.execute('SELECT secret_values, variables FROM ops_variableset WHERE id = %s', [variable_set.id.hex])
            raw_secrets, raw_variables = cursor.fetchone()
        self.assertNotIn('tok-secret-1', raw_inputs)
        self.assertNotIn('vs-secret-pw', raw_secrets)
        self.assertNotIn('vs-secret-pw', str(raw_variables))
        credential.refresh_from_db()
        self.assertEqual(credential.inputs, {'token': 'tok-secret-1'})
        # The operate log diffs fingerprints and shows ******.
        from audits.handler import OperatorLogHandler
        from audits.utils import model_to_dict_for_operate_log
        handler = OperatorLogHandler.__new__(OperatorLogHandler)
        for instance in (credential, variable_set):
            _before, after = handler.data_processing(None, model_to_dict_for_operate_log(instance))
            self.assertNotIn('tok-secret-1', json.dumps(after, default=str))
            self.assertNotIn('vs-secret-pw', json.dumps(after, default=str))
            self.assertIn('******', after.values())

    def test_credential_inputs_are_write_only(self) -> None:
        self.use(self.bob, self.team, ALL_PERMS)
        response = self.client.post(CREDENTIALS, {
            'name': 'git', 'kind': 'git',
            'inputs': {'username': 'deploy', 'ssh_key': SSH_KEY, 'ssh_key_passphrase': 'pass-phrase-1'},
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['inputs'], {'username': 'deploy'})
        self.assertEqual(response.data['inputs_set'], ['ssh_key', 'ssh_key_passphrase', 'username'])
        # The kind's default injectors.
        self.assertEqual(response.data['injectors']['file_env'], {'GIT_SSH_KEY_FILE': 'ssh_key'})
        self.assertNotIn('pass-phrase-1', str(response.content))
        url = f"{CREDENTIALS}{response.data['id']}/"
        detail = self.client.get(url)
        self.assertNotIn('pass-phrase-1', str(detail.content))
        self.assertNotIn('b3BlbnNzaC1rZXkt', str(detail.content))
        self.assertNotIn('b3BlbnNzaC1rZXkt', str(self.client.get(CREDENTIALS).content))

        # Empty or masked secrets keep their value; clear_inputs removes optional ones.
        response = self.client.patch(url, {'inputs': {'ssh_key': '', 'ssh_key_passphrase': SECRET_MASK,
                                                      'username': 'ci'}}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        credential = Credential.objects.get(id=response.data['id'])
        self.assertEqual(credential.inputs['ssh_key'], SSH_KEY)
        self.assertEqual(credential.inputs['ssh_key_passphrase'], 'pass-phrase-1')
        self.assertEqual(credential.inputs['username'], 'ci')
        response = self.client.patch(url, {'clear_inputs': ['ssh_key_passphrase']}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn('ssh_key_passphrase', Credential.objects.get(id=credential.id).inputs)
        # The kind is fixed.
        response = self.client.patch(url, {'kind': 'vault'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_kind_rules(self) -> None:
        with self.assertRaises(BindingError):
            clean_credential_inputs('git', {'username': 'x'})
        with self.assertRaises(BindingError):
            clean_credential_inputs('git', {'password': 'p', 'ssh_key_passphrase': 'x'})
        with self.assertRaises(BindingError):
            clean_credential_inputs('vault', {})
        with self.assertRaises(BindingError):
            clean_credential_inputs('http_token', {'token': 't', 'other': 'x'})
        self.assertEqual(clean_credential_inputs('http_token', {'token': 'abcd'}),
                         {'token': 'abcd', 'header': 'Authorization'})
        with self.assertRaises(BindingError):
            clean_credential_inputs('generic', {'bad-name': 'x'})
        with self.assertRaises(BindingError):
            clean_injectors('vault', {'env': {'X': 'vault_password'}}, {'vault_password': 'p'})
        with self.assertRaises(BindingError):
            clean_injectors('generic', {'env': {'X': 'missing'}}, {'token': 't'})
        with self.assertRaises(BindingError):
            clean_injectors('generic', {'env': {'X': 'token'}, 'file_env': {'X': 'token'}}, {'token': 't'})

    def test_variable_set_secrets_are_write_only(self) -> None:
        self.use(self.bob, self.team, ALL_PERMS)
        response = self.client.post(VARIABLE_SETS, {'name': 'prod', 'variables': [
            {'name': 'region', 'value': 'eu'},
            {'name': 'db_password', 'value': 'vs-secret-pw', 'secret': True},
        ]}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['variables'], [
            {'name': 'region', 'value': 'eu', 'secret': False},
            {'name': 'db_password', 'value': '', 'secret': True},
        ])
        self.assertNotIn('vs-secret-pw', str(response.content))
        url = f"{VARIABLE_SETS}{response.data['id']}/"
        response = self.client.patch(url, {'variables': [
            {'name': 'db_password', 'value': '', 'secret': True}, {'name': 'region', 'value': 'us'},
        ]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        variable_set = VariableSet.objects.get(id=response.data['id'])
        self.assertEqual(variable_set.secret_values, {'db_password': 'vs-secret-pw'})
        self.assertEqual([v['name'] for v in variable_set.variables], ['db_password', 'region'])
        # A new secret needs a value.
        response = self.client.patch(url, {'variables': [{'name': 'token', 'secret': True}]}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_grouped_variables_and_required_secrets(self) -> None:
        self.use(self.bob, self.team, ALL_PERMS)
        for kind, inputs, secret in (
            ('username_password', {'username': 'operator', 'password': 'private-value'}, 'password'),
            ('ssh_key', {'ssh_key': SSH_KEY}, 'ssh_key'),
        ):
            response = self.client.post(CREDENTIALS, {
                'name': kind, 'kind': kind, 'group': 'prod', 'inputs': inputs,
            }, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(response.data['group'], 'prod')
            self.assertNotIn(inputs[secret], str(response.data))
            self.assertIn(secret, response.data['inputs_set'])
            self.assertTrue(response.data['injectors'])
            url = f"{CREDENTIALS}{response.data['id']}/"
            self.assertEqual(self.client.patch(url, {'clear_inputs': [secret]}, format='json').status_code, 400)
            response = self.client.patch(url, {'group': 'dev'}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(Credential.objects.get(pk=response.data['id']).inputs, inputs)
        response = self.client.post(VARIABLE_SETS, {
            'name': 'region', 'group': 'prod', 'variables': [{'name': 'region', 'value': 'east'}],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['group'], 'prod')

    def test_kinds_metadata(self) -> None:
        self.use(self.erin, self.team, CREDENTIAL_PERMS)
        response = self.client.get(f'{CREDENTIALS}kinds/')
        self.assertEqual(response.status_code, 200, response.data)
        kinds = {k['value']: k for k in response.data}
        self.assertEqual(set(kinds), {'git', 'http_token', 'vault', 'generic', 'username_password', 'ssh_key'})
        self.assertTrue(kinds['generic']['user_fields'])
        self.assertFalse(kinds['vault']['user_injectors'])
        self.assertTrue(next(f for f in kinds['git']['fields'] if f['name'] == 'ssh_key')['multiline'])


class NameTests(CredentialTestCase):
    def test_env_deny_list(self) -> None:
        for name in ('PATH', 'path', 'LD_PRELOAD', 'DYLD_INSERT_LIBRARIES', 'PYTHONPATH', 'ANSIBLE_CONFIG',
                     'ANSIBLE_VAULT_PASSWORD_FILE', 'HOME', 'SSH_AUTH_SOCK', 'BASH_ENV', 'GIT_SSH_COMMAND',
                     'https_proxy', 'JMS_X', 'LC_ALL', 'BASH_FUNC_x%%', '1X', 'A-B'):
            with self.assertRaises(BindingError, msg=name):
                check_env_name(name)
        self.assertIn('IFS', DENIED_ENV_NAMES)
        for name in ('API_TOKEN', 'GIT_PASSWORD', 'AWS_SECRET_ACCESS_KEY', 'VAULT_TOKEN'):
            self.assertEqual(check_env_name(name), name)

    def test_variable_names(self) -> None:
        for name in ('ansible_host', 'jms_ansible_user', 'jms_asset', 'asset', 'jms_username', 'job_id',
                     'custom_become_user', '1x', 'a-b', ''):
            with self.assertRaises(BindingError, msg=name):
                check_binding_var_name(name)
        self.assertEqual(check_binding_var_name('region'), 'region')
        self.use(self.bob, self.team, ALL_PERMS)
        response = self.client.post(VARIABLE_SETS, {'name': 'x', 'variables': [
            {'name': 'ansible_user', 'value': 'root'}]}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        response = self.client.post(CREDENTIALS, {
            'name': 'x', 'kind': 'generic', 'inputs': {'t': 'v'}, 'injectors': {'env': {'LD_PRELOAD': 't'}},
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)


class BindingTests(CredentialTestCase):
    def test_template_binds_in_order_and_revisions_keep_ids_only(self) -> None:
        first = self.variable_set('first')
        second = self.variable_set('second', [{'name': 'region', 'value': 'us', 'secret': False}], {})
        credential = self.credential()
        self.use(self.bob, self.team, ALL_PERMS)
        response = self.client.post(TEMPLATES, {
            'name': 'deploy', 'type': 'adhoc', 'module': 'shell', 'args': 'echo {{ jms_region }}',
            'assets': [str(self.web.id)], 'runas': 'ops', 'runas_policy': 'skip', 'is_periodic': False,
            'variable_sets': [str(second.id), str(first.id)], 'credentials': [str(credential.id)],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual([v['name'] for v in response.data['variable_sets']], ['second', 'first'])
        self.assertEqual(response.data['credentials'], [{'id': str(credential.id), 'name': 'api', 'kind': 'generic'}])
        job = JobTemplate.objects.get(id=response.data['id'])
        content = job.latest_revision.content
        self.assertEqual(content['variable_sets'], [str(second.id), str(first.id)])
        self.assertEqual(content['credentials'], [str(credential.id)])
        self.assertNotIn('tok-secret-1', json.dumps(content))
        self.assertNotIn('vs-secret-pw', json.dumps(content))

        detail = self.client.get(f'{TEMPLATES}{job.id}/').data
        sources = {v['name']: v['variable_set']['name'] for v in detail['binding_variables']}
        self.assertEqual(sources, {'jms_region': 'first', 'jms_db_password': 'first'})

        # Restoring code must not change the order of the current bindings.
        original = job.latest_revision
        response = self.client.patch(f'{TEMPLATES}{job.id}/', {
            'variable_sets': [str(first.id), str(second.id)]}, format='json')
        self.assertEqual([v['name'] for v in response.data['variable_sets']], ['first', 'second'])
        job.refresh_from_db()
        revert_draft(job, original, self.bob)
        job.refresh_from_db()
        self.assertEqual(job.latest_revision.content['variable_sets'], [str(first.id), str(second.id)])
        self.assertFalse(has_unpublished_changes(job))

    def test_templates_without_bindings_keep_their_content_hash(self) -> None:
        job = self.make_job(self.bob, self.team)
        self.assertNotIn('variable_sets', job.latest_revision.content)
        self.assertFalse(has_unpublished_changes(job))

    def test_cross_workspace_bindings_are_rejected(self) -> None:
        other = Workspace.objects.create(name='Other', type='team', org_id=self.org.id)
        foreign_set = self.variable_set('foreign', workspace=other)
        foreign_cred = self.credential('foreign', workspace=other)
        job = self.make_job(self.bob, self.team)
        self.use(self.bob, self.team, ALL_PERMS)
        for data in ({'variable_sets': [str(foreign_set.id)]}, {'credentials': [str(foreign_cred.id)]}):
            response = self.client.patch(f'{TEMPLATES}{job.id}/', data, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertNotIn('foreign', str(response.data))

        # And at run time, if a revision refers to one of another workspace.
        self.bind(job, [foreign_set])
        execution = JobExecution(job_template=job, job_version=job.version, is_draft_run=True, org_id=self.org.id)
        with self.assertRaises(BindingError):
            execution.run_bindings  # noqa: B018

    def test_credential_extra_vars_may_not_hide_parameters(self) -> None:
        credential = self.credential(injectors={'extra_vars': {'token': 'token'}})
        job = self.make_job(self.bob, self.team)
        Variable.objects.create(job_template=job, name='Token', var_name='token', creator=self.bob)
        self.use(self.bob, self.team, ALL_PERMS)
        response = self.client.patch(f'{TEMPLATES}{job.id}/', {'credentials': [str(credential.id)]}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        # A variable set variable of the same name clashes too.
        Variable.objects.filter(job_template=job).delete()
        variable_set = self.variable_set('tokens', [{'name': 'token', 'value': 'x', 'secret': False}], {})
        response = self.client.patch(f'{TEMPLATES}{job.id}/', {
            'credentials': [str(credential.id)], 'variable_sets': [str(variable_set.id)]}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        # A clash that appears later fails the run clearly.
        self.bind(job, [variable_set], [credential])
        with self.assertRaises(BindingError):
            resolve_bindings([str(variable_set.id)], [str(credential.id)], workspace_id=self.team.id,
                             job_type=Types.playbook)

    def test_bound_resources_cannot_be_deleted(self) -> None:
        credential = self.credential()
        variable_set = self.variable_set()
        job = self.make_job(self.bob, self.team)
        self.bind(job, [variable_set], [credential])
        self.use(self.bob, self.team, ALL_PERMS)
        for url in (f'{CREDENTIALS}{credential.id}/', f'{VARIABLE_SETS}{variable_set.id}/'):
            response = self.client.delete(url)
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('uptime', str(response.data))
        # Published revisions may still refer to deleted ones: their runs fail clearly.
        publish(job, self.bob)
        self.bind(job)
        self.assertEqual(self.client.delete(f'{CREDENTIALS}{credential.id}/').status_code, 204)
        execution = JobExecution.objects.create(
            job_template=job, job_version=job.version, template_revision=job.latest_revision, org_id=self.org.id,
        )
        with self.assertRaisesRegex(BindingError, 'no longer exists'):
            execution.record_bindings()
        # Deleting the workspace takes everything with it.
        self.team.delete()
        self.assertFalse(VariableSet.objects.filter(id=variable_set.id).exists())


class PrecedenceTests(CredentialTestCase):
    def test_variable_sets_parameters_and_credentials(self) -> None:
        first = self.variable_set('first', [
            {'name': 'region', 'value': 'eu', 'secret': False},
            {'name': 'tier', 'value': 'base', 'secret': False},
            {'name': 'size', 'value': 'small', 'secret': False},
            {'name': 'zone', 'value': 'a', 'secret': False},
        ], {})
        second = self.variable_set('second', [{'name': 'region', 'value': 'us', 'secret': False}], {})
        credential = self.credential(inputs={'token': 'tok-secret-1'}, injectors={'extra_vars': {'api_token': 'token'}})
        job = self.make_job(self.bob, self.team, args='echo {{ jms_region }}')
        Variable.objects.bulk_create([
            Variable(job_template=job, name='Tier', var_name='tier', default_value='default'),
            Variable(job_template=job, name='Size', var_name='size', default_value='medium'),
            Variable(job_template=job, name='Zone', var_name='zone'),  # no default
        ])
        self.bind(job, [first, second], [credential])
        publish(job, self.bob)
        self.use(self.dave, self.team, JOB_PERMS)
        response = self.client.post(EXECUTIONS, {'job': str(job.id), 'parameters': {'size': 'large'}}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        execution = JobExecution.objects.get(id=response.data['task_id'])
        # Variable sets are inventory variables (all.vars), parameters extra vars.
        extra_vars, inventory_vars = execution.extra_vars, execution.inventory_vars
        self.assertEqual(inventory_vars['jms_region'], 'us')   # later variable set wins
        self.assertNotIn('jms_region', extra_vars)
        self.assertEqual(extra_vars['jms_tier'], 'default')    # parameter default beats variable sets
        self.assertEqual(extra_vars['jms_size'], 'large')      # run input beats defaults
        self.assertNotIn('jms_zone', extra_vars)                # an empty parameter keeps the set's value
        self.assertEqual(inventory_vars['jms_zone'], 'a')
        self.assertEqual(extra_vars['jms_api_token'], 'tok-secret-1')
        self.assertEqual(execution.rendered_args, 'echo us')
        # Values stay literal.
        VariableSet.objects.filter(id=second.id).update(
            variables=[{'name': 'region', 'value': "{{ lookup('pipe','id') }}", 'secret': False}])
        execution = JobExecution.objects.get(id=execution.id)
        data = structure_inventory({'all': {'hosts': {}}}, execution.target_plan, execution.run_bindings.variables)
        self.assertNotIn('{{ lookup', data['all']['vars']['jms_region'])

        # The snapshot names what was used, never values; retries read current values.
        execution.record_bindings()
        execution.refresh_from_db()
        self.assertEqual([v['name'] for v in execution.bindings['variable_sets']], ['first', 'second'])
        self.assertEqual(execution.bindings['credentials'][0]['kind'], 'generic')
        self.assertNotIn('tok-secret-1', json.dumps(execution.bindings))
        Credential.objects.filter(id=credential.id).update(inputs={'token': 'rotated-token-2'})
        self.assertEqual(JobExecution.objects.get(id=execution.id).extra_vars['jms_api_token'], 'rotated-token-2')

    def test_draft_runs_use_the_draft_bindings(self) -> None:
        variable_set = self.variable_set()
        job = self.make_job(self.bob, self.team)
        self.bind(job, [variable_set])
        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.post(EXECUTIONS, {'job': str(job.id), 'draft': True}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        execution = JobExecution.objects.get(id=response.data['task_id'])
        self.assertEqual(execution.inventory_vars['jms_region'], 'eu')
        # The published revision has no bindings.
        response = self.client.post(EXECUTIONS, {'job': str(job.id)}, format='json')
        self.assertNotIn('jms_region', JobExecution.objects.get(id=response.data['task_id']).inventory_vars)


class InjectionTests(CredentialTestCase):
    def test_env_extra_vars_files_and_vault(self) -> None:
        generic = self.credential('generic', inputs={'token': 'tok-secret-1', 'key': 'file-secret-2'}, injectors={
            'env': {'API_TOKEN': 'token'}, 'extra_vars': {'api_token': 'token'},
            'file_env': {'KEY_FILE': 'key'}, 'file_extra_vars': {'key_file': 'key'},
        })
        vault = self.credential('vault', kind='vault', inputs={'vault_password': 'vault-pw-3'}, injectors={})
        bindings = resolve_bindings([], [str(generic.id), str(vault.id)], workspace_id=self.team.id,
                                    job_type=Types.playbook)
        key_name = f'{generic.id.hex[:12]}_key'
        self.assertEqual(bindings.env['API_TOKEN'], 'tok-secret-1')
        self.assertEqual(bindings.env['KEY_FILE'], f'../credentials/{key_name}')
        self.assertEqual(bindings.extra_vars, {'jms_api_token': 'tok-secret-1',
                                               'jms_key_file': f'../credentials/{key_name}'})
        self.assertEqual(bindings.env['ANSIBLE_VAULT_PASSWORD_FILE'], f'../credentials/{vault.id.hex[:12]}_vault_password')
        self.assertEqual(set(bindings.secrets), {'tok-secret-1', 'file-secret-2', 'vault-pw-3'})
        # Ad hoc commands run in the private data dir.
        adhoc = resolve_bindings([], [str(generic.id)], workspace_id=self.team.id, job_type=Types.adhoc)
        self.assertEqual(adhoc.env['KEY_FILE'], f'credentials/{key_name}')

        private_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, private_dir, True)
        bindings.write_files(private_dir)
        directory = Path(private_dir, 'credentials')
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for path in directory.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual((directory / key_name).read_text(), 'file-secret-2')
        bindings.remove_files(private_dir)
        self.assertFalse(directory.exists())

        # Several vault credentials need vault IDs and use the identity list.
        other = self.credential('vault2', kind='vault', inputs={'vault_password': 'vault-pw-4', 'vault_id': 'prod'},
                                injectors={})
        bindings = resolve_bindings([], [str(vault.id), str(other.id)], workspace_id=self.team.id,
                                    job_type=Types.playbook)
        self.assertEqual(bindings.env['ANSIBLE_VAULT_IDENTITY_LIST'].split(','), [
            f'default@../credentials/{vault.id.hex[:12]}_vault_password',
            f'prod@../credentials/{other.id.hex[:12]}_vault_password',
        ])

    def test_runner_gets_env_and_files_are_removed_after_the_run(self) -> None:
        credential = self.credential(inputs={'token': 'tok-secret-1'},
                                     injectors={'env': {'API_TOKEN': 'token'}, 'file_env': {'TOKEN_FILE': 'token'}})
        job = self.make_job(self.bob, self.team)
        self.bind(job, [], [credential])
        execution = JobExecution.objects.create(job_template=job, job_version=job.version, is_draft_run=True,
                                                org_id=self.org.id, creator=self.bob)
        seen = {}

        class FakeRunner:
            envs: dict = {}

            def __init__(self, *args, **kwargs):
                self.envs = {}

            def run(self, **kwargs):
                # What ansible-runner leaves behind.
                Path(execution.private_dir, 'env').mkdir(parents=True, exist_ok=True)
                Path(execution.private_dir, 'env', 'envvars').write_text(json.dumps(seen['env']))
                Path(execution.private_dir, 'artifacts', 'run').mkdir(parents=True, exist_ok=True)
                Path(execution.private_dir, 'artifacts', 'run', 'command').write_text(json.dumps(seen['env']))
                path = Path(execution.private_dir, seen['env']['TOKEN_FILE'])
                seen['file'] = path.read_text()
                print('token is tok-secret-1')
                raise RuntimeError('boom tok-secret-1')

        def get_runner(original=JobExecution.get_runner):
            runner = FakeRunner()
            runner.envs.update(execution.run_bindings.env)
            seen['env'] = runner.envs
            return runner

        from assets.automations.base.manager import SSHTunnelManager
        logged = self.enterContext(self.assertLogs(level='ERROR'))
        with patch.object(JobExecution, 'get_runner', side_effect=get_runner), \
                patch.object(JobExecution, 'before_start', side_effect=execution.record_bindings), \
                patch.object(SSHTunnelManager, 'local_gateway_prepare'), \
                patch.object(SSHTunnelManager, 'local_gateway_clean'), \
                patch('ops.models.job.TaskLogCallback'):
            execution.start()
        self.assertEqual(seen['env']['API_TOKEN'], 'tok-secret-1')
        self.assertEqual(seen['file'], 'tok-secret-1')
        self.assertFalse(Path(execution.private_dir, 'credentials').exists())
        self.assertFalse(Path(execution.private_dir, 'env', 'envvars').exists())
        self.assertFalse(Path(execution.private_dir, 'artifacts', 'run', 'command').exists())
        execution.refresh_from_db()
        self.assertEqual(execution.summary['error'], f'boom {SECRET_MASK}')
        self.assertNotIn('tok-secret-1', '\n'.join(logged.output))
        self.assertEqual(execution.bindings['credentials'][0]['name'], 'api')

    def test_vault_env_and_files_work_with_ansible(self) -> None:
        """A real ansible-playbook run with the injected env, relative paths and vault."""
        ansible_playbook = shutil.which('ansible-playbook', path=os.path.dirname(sys.executable))
        ansible_vault = shutil.which('ansible-vault', path=os.path.dirname(sys.executable))
        if not ansible_playbook or not ansible_vault:
            self.skipTest('Ansible is not installed')
        generic = self.credential('generic', inputs={'token': 'tok-secret-1', 'key': 'file-secret-2'}, injectors={
            'env': {'API_TOKEN': 'token'}, 'file_extra_vars': {'key_file': 'key'},
        })
        vault = self.credential('vault', kind='vault', inputs={'vault_password': 'vault-pw-3'}, injectors={})
        bindings = resolve_bindings([], [str(generic.id), str(vault.id)], workspace_id=self.team.id,
                                    job_type=Types.playbook)
        private_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, private_dir, True)
        project = Path(private_dir, 'project')
        project.mkdir()
        bindings.write_files(private_dir)
        secret_vars = project / 'secret.yml'
        secret_vars.write_text('vaulted: from-the-vault\n')
        password_file = Path(private_dir, 'pw')
        password_file.write_text('vault-pw-3')
        subprocess.run([ansible_vault, 'encrypt', '--vault-password-file', str(password_file), str(secret_vars)],
                       check=True, capture_output=True)
        out = Path(private_dir, 'copied')
        (project / 'site.yml').write_text(
            '- hosts: localhost\n  gather_facts: false\n  vars_files: [secret.yml]\n  tasks:\n'
            '    - setup:\n        gather_subset: ["!all", "!min", "env"]\n'
            '    - debug:\n        msg: "{{ vaulted }}|{{ ansible_env.API_TOKEN }}"\n'
            f'    - copy:\n        src: "{{{{ jms_key_file }}}}"\n        dest: {out}\n'
        )
        # JumpServer's Ansible disables local connections and the env and file lookups
        # outside super mode; this test only checks what the run receives.
        env = {**os.environ, **bindings.env, 'ANSIBLE_LOCALHOST_WARNING': 'false', 'ANSIBLE_NOCOLOR': '1',
               'ANSIBLE_SUPER_MODE': '1'}
        env.pop('ANSIBLE_CONFIG', None)
        result = subprocess.run(
            [ansible_playbook, '-i', 'localhost,', '-c', 'local', 'site.yml', '-e', json.dumps(bindings.extra_vars)],
            cwd=project, env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('from-the-vault|tok-secret-1', result.stdout)
        self.assertEqual(out.read_text(), 'file-secret-2')
        masked = SecretMasker(bindings.secrets).text(result.stdout)
        self.assertNotIn('tok-secret-1', masked)


class MaskingTests(CredentialTestCase):
    def test_masker_covers_binding_secrets(self) -> None:
        variable_set = self.variable_set()
        credential = self.credential(inputs={'token': 'tok-secret-1', 'key': SSH_KEY},
                                     injectors={'file_env': {'KEY_FILE': 'key'}})
        job = self.make_job(self.bob, self.team)
        self.bind(job, [variable_set], [credential])
        execution = JobExecution.objects.create(job_template=job, job_version=job.version, is_draft_run=True,
                                                org_id=self.org.id)
        masker = execution.secret_masker
        self.assertEqual(masker.text('pw=vs-secret-pw tok-secret-1'), f'pw={SECRET_MASK} {SECRET_MASK}')
        # `cat` of a key file: whole, JSON-escaped, and line by line (stdout_lines).
        self.assertNotIn('b3BlbnNzaC1rZXkt', masker.text(SSH_KEY))
        self.assertNotIn('b3BlbnNzaC1rZXkt', masker.text(json.dumps({'stdout': SSH_KEY})))
        lines = masker.data({'stdout_lines': SSH_KEY.splitlines()})
        self.assertNotIn('b3BlbnNzaC1rZXkt', json.dumps(lines))
        # Results and summaries.
        execution.set_error('cat: tok-secret-1')
        execution.refresh_from_db()
        self.assertEqual(execution.summary['error'], f'cat: {SECRET_MASK}')


class PermissionTests(CredentialTestCase):
    def test_workspace_roles(self) -> None:
        credential = self.credential()
        variable_set = self.variable_set()
        job = self.make_job(self.bob, self.team)
        self.bind(job, [variable_set], [credential])
        publish(job, self.bob)
        detail = f'{CREDENTIALS}{credential.id}/'
        # Viewers see metadata only.
        self.use(self.erin, self.team, ALL_PERMS)
        response = self.client.get(CREDENTIALS)
        self.assertEqual([c['id'] for c in response.data], [str(credential.id)])
        self.assertNotIn('tok-secret-1', str(response.content))
        self.assertNotIn('vs-secret-pw', str(self.client.get(f'{VARIABLE_SETS}{variable_set.id}/').content))
        self.assertEqual(self.client.patch(detail, {'comment': 'x'}, format='json').status_code, 403)
        self.assertEqual(self.client.delete(detail).status_code, 403)
        response = self.client.post(CREDENTIALS, {'name': 'n', 'kind': 'generic', 'inputs': {'a': 'b'}}, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        # Operators run templates that bind them, but cannot manage them.
        self.use(self.dave, self.team, ALL_PERMS)
        self.assertEqual(self.client.patch(detail, {'comment': 'x'}, format='json').status_code, 403)
        response = self.client.post(EXECUTIONS, {'job': str(job.id)}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        # Editors manage them.
        self.use(self.bob, self.team, ALL_PERMS)
        self.assertEqual(self.client.patch(detail, {'comment': 'x'}, format='json').status_code, 200)
        # Others see nothing.
        self.use(self.carol, self.team, ALL_PERMS)
        self.assertEqual(self.client.get(detail).status_code, 404)
        # RBAC still applies.
        self.use(self.bob, self.team, JOB_PERMS)
        self.assertEqual(self.client.get(CREDENTIALS).status_code, 403)

    def test_rbac_registration(self) -> None:
        from rbac.builtin import user_perms
        from rbac.const import exclude_permissions
        from rbac.tree import special_pid_mapper
        self.assertIn(('ops', 'credential', '*', '*'), user_perms)
        self.assertIn(('ops', 'variableset', '*', '*'), user_perms)
        self.assertEqual(special_pid_mapper['ops.credential'], 'operation_center')
        self.assertIn(('ops', 'jobtemplatecredential', '*', '*'), exclude_permissions)


class MarketTests(CredentialTestCase):
    def test_market_items_carry_no_bindings(self) -> None:
        script = Script.objects.create(name='s', module='shell', args='echo', creator=self.bob, workspace=self.team)
        publish(script, self.bob)
        job = self.make_job(self.bob, self.team, script=script)
        self.bind(job, [self.variable_set()], [self.credential()])
        publish(job, self.bob)
        item = publish_library_item(script, publisher=self.bob)
        self.assertEqual(set(item.content), {'module', 'args', 'parameters'})
        dumped = json.dumps(item.content)
        self.assertNotIn('credential', dumped)
        self.assertNotIn('vs-secret-pw', dumped)

        # Job template items name what the template was bound to, never ids or values.
        item = publish_library_item(job, publisher=self.bob, name='job')
        requires = item.content['requires']
        self.assertEqual(requires['variable_sets'], ['base'])
        self.assertEqual(requires['credentials'], [{'name': 'api', 'kind': 'generic'}])
        dumped = json.dumps(item.content)
        for value in ('vs-secret-pw', 'tok-secret-1', 'API_TOKEN', str(self.team.id)):
            self.assertNotIn(value, dumped)


class EnvironmentTests(CredentialTestCase):
    inventories = '/api/v1/ops/inventories/'

    def setUp(self) -> None:
        super().setUp()
        self.use(self.bob, self.team, ALL_PERMS + ('ops.view_inventory', 'ops.add_inventory', 'ops.change_inventory'))
        self.base = self.variable_set()
        self.api = self.credential()
        self.extra = self.credential(name='other', injectors={'env': {'OTHER': 'token'}})
        response = self.client.post(self.inventories, {
            'name': 'production', 'definition': {
                'ranges': [{'kind': 'assets', 'ids': [str(self.web.pk)], 'account': 'ops'}], 'vars': {'tier': 'prod'},
            },
            'variable_sets': [str(self.base.pk)], 'credentials': [str(self.api.pk), str(self.extra.pk)],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.inventory = Inventory.objects.get(pk=response.data['id'])
        self.url = f'{self.inventories}{self.inventory.pk}/'

    def create_job(self, **kwargs: object) -> JobTemplate:
        response = self.client.post(TEMPLATES, {
            'name': 'check', 'type': 'adhoc', 'module': 'shell', 'args': 'id', 'runas': 'ops',
            'inventory': str(self.inventory.pk), 'is_periodic': False, **kwargs,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return JobTemplate.objects.get(pk=response.data['id'])

    def run_job(self, job: JobTemplate, **kwargs: object) -> JobExecution:
        response = self.client.post(EXECUTIONS, {'job': str(job.pk), **kwargs}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return JobExecution.objects.get(pk=response.data['task_id'])

    def test_bound_inputs_follow_the_revision_without_recording_secrets(self) -> None:
        script = Script.objects.create(name='example', module='shell', args='echo {{ jms_region }}',
                                       workspace=self.team, creator=self.bob)
        Variable.objects.create(script=script, name='Region', var_name='region', required=True)
        Variable.objects.create(script=script, name='Token', var_name='token', type='secret', required=True)
        Variable.objects.create(script=script, name='Proxy', var_name='HTTP_PROXY', required=True,
                                extra_args={'usage': 'environment'})
        Variable.objects.create(script=script, name='API', var_name='api', required=True,
                                extra_args={'usage': 'credential', 'credential_kind': 'generic'})
        publish(script, self.bob)
        mapping = {'token': {'source': 'variable', 'name': 'db_password'},
                   'HTTP_PROXY': {'source': 'value', 'value': 'http://proxy:8080'},
                   'api': {'source': 'credential', 'id': str(self.api.pk)}}
        job = self.create_job(script=str(script.pk), input_bindings=mapping, inventory_credentials=[str(self.api.pk)])
        execution = self.run_job(job)
        form = self.client.get(f'/api/v1/ops/variables/form-data/?job={job.pk}')
        self.assertEqual(form.status_code, 200, form.data)
        self.assertEqual([item['var_name'] for item in form.data['parameters']], ['region'])
        self.assertFalse(form.data['parameters'][0]['required'])
        self.assertNotIn('vs-secret-pw', str(form.data))
        self.assertEqual(execution.rendered_args, 'echo eu')
        self.assertEqual(execution.extra_vars['jms_token'], 'vs-secret-pw')
        self.assertEqual(execution.extra_vars['jms_HTTP_PROXY'], 'http://proxy:8080')
        self.assertEqual(execution.run_bindings.remote_names, {'HTTP_PROXY'})
        self.assertNotIn('HTTP_PROXY', execution.run_bindings.env)
        self.assertIn('API_TOKEN', execution.run_bindings.env)
        self.assertNotIn('vs-secret-pw', str(execution.parameters))
        self.assertNotIn('vs-secret-pw', str(job.latest_revision.content))
        self.assertEqual(self.run_job(job, parameters={'region': 'us'}).rendered_args, 'echo us')
        response = self.client.post(EXECUTIONS, {'job': str(job.pk), 'parameters': {'token': 'x'}}, format='json')
        self.assertEqual(response.status_code, 400)
        for change in ({'inventory_credentials': []}, {'input_bindings': {}},
                       {'input_bindings': {**mapping, 'token': {'source': 'value', 'value': 'secret'}}}):
            response = self.client.patch(TEMPLATES + str(job.pk) + '/', change, format='json')
            self.assertEqual(response.status_code, 400, response.data)

    def test_job_input_types_and_schedule(self) -> None:
        job = self.create_job(variable=[
            {'name': 'Zone', 'var_name': 'zone', 'type': 'text', 'required': True},
            {'name': 'Count', 'var_name': 'count', 'type': 'number', 'required': True},
            {'name': 'Tier', 'var_name': 'tier', 'type': 'text', 'required': True},
        ], input_bindings={'zone': {'source': 'runtime'}, 'count': {'source': 'value', 'value': 0}})
        execution = self.run_job(job, parameters={'zone': 'west'})
        self.assertEqual(execution.extra_vars['jms_count'], 0)
        self.assertEqual(execution.inventory_vars['jms_tier'], 'prod')
        response = self.client.post(EXECUTIONS, {'job': str(job.pk)}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.client.patch(TEMPLATES + str(job.pk) + '/', {'is_periodic': True, 'interval': 300},
                                     format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('input_bindings', response.data)

    def test_scheduled_inputs_keep_published_sources_and_follow_rotation(self) -> None:
        from ops.job_execution import _prepare_scheduled_execution
        job = self.create_job(
            is_periodic=True, interval=300, args='echo {{ jms_zone }}',
            variable=[{'name': 'Zone', 'var_name': 'zone', 'type': 'text', 'required': True}],
            input_bindings={'zone': {'source': 'variable', 'name': 'region'}},
        )
        first = job.latest_revision
        assert first is not None
        job.input_bindings = {'zone': {'source': 'value', 'value': 'draft'}}
        job.save()
        self.base.variables = [{'name': 'region', 'value': 'west'}]
        self.base.save()
        execution = _prepare_scheduled_execution(job.pk)
        self.assertIsNotNone(execution)
        assert execution is not None
        self.assertEqual(execution.rendered_args, 'echo west')
        self.assertNotIn('jms_zone', execution.parameters)
        publish(job, self.bob)
        self.assertEqual(self.run_job(job).rendered_args, 'echo draft')
        revert_draft(job, first, self.bob)
        job.refresh_from_db()
        self.assertEqual(job.input_bindings, {'zone': {'source': 'value', 'value': 'draft'}})

    def test_environment_inherits_variables_and_only_selected_credentials(self) -> None:
        job = self.create_job()
        execution = self.run_job(job)
        self.assertEqual(execution.inventory_vars['jms_region'], 'eu')
        self.assertEqual(execution.inventory_vars['jms_tier'], 'prod')
        self.assertEqual(execution.run_bindings.env, {})
        override = self.variable_set('override', [{'name': 'region', 'value': 'us'}])
        update = {'inventory_credentials': [str(self.api.pk)], 'variable_sets': [str(override.pk)]}
        response = self.client.patch(f'{TEMPLATES}{job.id}/', update, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        job.refresh_from_db()
        publish(job, self.bob)
        self.api.inputs = {'token': 'new-secret'}
        self.api.save()
        execution = self.run_job(job)
        self.assertEqual(execution.inventory_vars['jms_region'], 'us')
        self.assertEqual(execution.run_bindings.env, {'API_TOKEN': 'new-secret'})
        self.assertNotIn('new-secret', str(execution.run_bindings.snapshot))
        self.assertEqual(execution.secret_masker.text('new-secret'), SECRET_MASK)
        detail = self.client.get(f'{TEMPLATES}{job.id}/').data
        self.assertEqual(detail['environment']['credentials'][0]['name'], 'api')
        values = {item['name']: item['value'] for item in detail['binding_variables']}
        self.assertEqual(values['jms_region'], 'us')
        self.assertEqual(values['jms_db_password'], '')

    def test_market_names_only_the_environment_resources_used_by_the_job(self) -> None:
        job = self.create_job(inventory_credentials=[str(self.api.pk)])
        item = publish_library_item(job, publisher=self.bob)
        requires = item.content['requires']
        self.assertEqual(requires['variable_sets'], ['base'])
        self.assertEqual(requires['credentials'], [{'name': 'api', 'kind': 'generic'}])
        for value in ('vs-secret-pw', 'tok-secret-1', str(self.api.pk), str(self.base.pk)):
            self.assertNotIn(value, json.dumps(item.content))

    def test_drafts_pins_removal_and_revert(self) -> None:
        job = self.create_job(inventory_credentials=[str(self.api.pk)], inventory_revision=1)
        first = self.inventory.latest_revision
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first.content['variable_sets'], [str(self.base.pk)])
        for payload in (first.content, self.client.get(self.url).data, self.client.get(self.url + 'bindings/').data):
            self.assertNotIn('tok-secret-1', str(payload))
            self.assertNotIn('vs-secret-pw', str(payload))
        response = self.client.patch(self.url, {'credentials': [], 'variable_sets': []}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['has_unpublished_changes'])
        with self.assertRaises(BindingError):
            _ = self.run_job(job, draft=True).run_bindings
        publish(self.inventory, self.bob)
        self.assertEqual(self.client.get(self.url + 'bindings/').data['credentials'], [])
        self.assertEqual(len(self.client.get(self.url + 'bindings/?revision=1').data['credentials']), 2)
        self.assertIn('API_TOKEN', self.run_job(job).run_bindings.env)
        job.inventory_revision = None
        job.save()
        publish(job, self.bob)
        with self.assertRaises(BindingError):
            _ = self.run_job(job).run_bindings
        revert_draft(self.inventory, first, self.bob)
        self.assertIn('API_TOKEN', self.run_job(job, draft=True).run_bindings.env)

    def test_credential_alternatives_are_checked_together_only_when_selected(self) -> None:
        alternate = self.credential(name='alternate', inputs={'token': 'alternate-token'})
        ids = [str(self.api.pk), str(alternate.pk)]
        response = self.client.patch(self.url, {'credentials': ids}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        publish(self.inventory, self.bob)
        job = self.create_job(inventory_credentials=ids[1:])
        self.assertEqual(self.run_job(job).run_bindings.env, {'API_TOKEN': 'alternate-token'})
        response = self.client.patch(f'{TEMPLATES}{job.id}/', {'inventory_credentials': ids}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('API_TOKEN', str(response.data))

    def test_workspace_conflicts_delete_and_unrelated_credentials(self) -> None:
        other = Workspace.objects.get_or_create_personal(self.bob)
        foreign = self.credential('foreign', workspace=other)
        conflict = self.credential('conflict', injectors={'extra_vars': {'tier': 'token'}})
        for data in ({'credentials': [str(foreign.pk)]}, {'credentials': [str(conflict.pk)]},
                     {'variable_sets': [str(self.base.pk)] * 2}):
            response = self.client.patch(self.url, data, format='json')
            self.assertEqual(response.status_code, 400, response.data)
        for url in (f'{CREDENTIALS}{self.api.pk}/', f'{VARIABLE_SETS}{self.base.pk}/'):
            self.assertEqual(self.client.get(url).data['used_by'][0]['type'], 'inventory')
            self.assertEqual(self.client.delete(url).status_code, 400)
        job = self.create_job()
        for data in ({'inventory_credentials': [str(foreign.pk)]}, {'inventory_credentials': [str(conflict.pk)]},
                     {'inventory_credentials': [str(self.api.pk)], 'credentials': [str(self.api.pk)]}):
            response = self.client.patch(f'{TEMPLATES}{job.pk}/', data, format='json')
            self.assertEqual(response.status_code, 400, response.data)


class TargetEnvironmentTests(SimpleTestCase):
    def test_commands_use_remote_environment_only(self) -> None:
        from ops.ansible.target_environment import stage_command
        from ops.job_inputs import check_remote_name
        with tempfile.TemporaryDirectory() as directory:
            params = {'module': 'shell', 'module_args': 'echo ok', 'host_pattern': 'all',
                      'private_data_dir': directory, 'envvars': {}}
            stage_command(params, {'HTTP_PROXY', 'no_proxy'})
            play = json.loads((Path(directory) / 'project/command.json').read_text())[0]
            self.assertEqual(play['environment'], {'HTTP_PROXY': '{{ jms_HTTP_PROXY }}', 'no_proxy': '{{ jms_no_proxy }}'})
            self.assertEqual(play['tasks'], [{'shell': 'echo ok'}])
            self.assertEqual(params['envvars'], {})
            self.assertNotIn('module', params)
        for key in ['PATH', 'LD_PRELOAD', 'GIT_PROXY']:
            with self.assertRaises(BindingError):
                check_remote_name(key)
        with self.assertRaises(BindingError):
            check_env_name('HTTP_PROXY')

    def test_staged_playbook_environment_keeps_tags_and_local_settings(self) -> None:
        import yaml
        from ops.ansible.target_environment import stage_environment
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entry = root / 'site.yml'
            entry.write_text('- import_playbook: child.yml\n')
            child = root / 'child.yml'
            child.write_text('- hosts: all\n  environment: {NO_PROXY: internal}\n  vars: {x: !unsafe literal}\n')
            stage_environment(root, entry.name, {'HTTP_PROXY', 'NO_PROXY'})
            text = child.read_text()
            self.assertIn('!unsafe', text)
            play = yaml.safe_load(text.replace('!unsafe', ''))[0]
            self.assertEqual(play['environment'][0]['HTTP_PROXY'], '{{ jms_HTTP_PROXY }}')
            self.assertEqual(play['environment'][1], {'NO_PROXY': 'internal'})
            entry.write_text('- import_playbook: ../outside.yml\n')
            with self.assertRaises(ValueError):
                stage_environment(root, entry.name, {'HTTP_PROXY'})
