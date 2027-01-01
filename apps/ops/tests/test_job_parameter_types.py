import io
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase

from ops.ansible.callback import TaskLogCallback
from ops.const import FieldType
from ops.models import JobExecution, Variable
from ops.revisions import publish
from ops.parameters import (
    SECRET_MASK, ParameterError, SecretMasker, check_definition, check_var_name, coerce_value,
    masking_output, render_arg_value, resolve_run_parameters,
)
from ops.serializers.variable import VariableFormDataSerializer, VariableSerializer
from .test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase


def var(name: str, kind: str = FieldType.text, **kwargs) -> Variable:
    return Variable(name=name.title(), var_name=name, type=kind, **kwargs)


class ParameterValueTests(SimpleTestCase):
    def test_types_are_coerced(self) -> None:
        self.assertEqual(coerce_value(var('n', FieldType.number), '42'), 42)
        self.assertEqual(coerce_value(var('n', FieldType.number, extra_args={'integer': False}), '1.5'), 1.5)
        self.assertIs(coerce_value(var('b', FieldType.bool), 'on'), True)
        self.assertIs(coerce_value(var('b', FieldType.bool), 'false'), False)
        multi = var('m', FieldType.multi_select, extra_args={'options': 'A:a\nB:b'})
        self.assertEqual(coerce_value(multi, ['b', 'a', 'b']), ['b', 'a'])
        self.assertEqual(coerce_value(multi, 'a,b'), ['a', 'b'])
        self.assertEqual(coerce_value(var('t', FieldType.textarea), 'line 1\nline 2'), 'line 1\nline 2')

    def test_values_are_validated(self) -> None:
        cases = [
            (var('n', FieldType.number, extra_args={'min': 1, 'max': 5}), 9),
            (var('n', FieldType.number), '1.5'),
            (var('n', FieldType.number), True),
            (var('b', FieldType.bool), 'maybe'),
            (var('s', FieldType.select, extra_args={'options': 'A:a'}), 'z'),
            (var('m', FieldType.multi_select, extra_args={'options': 'A:a'}), ['a', 'z']),
            (var('t', extra_args={'pattern': '[a-z]+'}), 'ABC'),
            (var('t', extra_args={'max_length': 3}), 'abcd'),
            (var('t', extra_args={'min_length': 3}), 'ab'),
            (var('t'), 'x' * 1025),
            (var('t', extra_args={'pattern': '(a+)+$'}), 'a' * 5000),
        ]
        for variable, value in cases:
            with self.subTest(type=variable.type, value=str(value)[:20]), self.assertRaises(ParameterError):
                coerce_value(variable, value)

    def test_definitions_are_checked(self) -> None:
        self.assertEqual(check_definition(FieldType.number, {'min': '1', 'max': 10}),
                         {'integer': True, 'min': 1, 'max': 10})
        self.assertEqual(check_definition(FieldType.select, {'options': ' A:a \n\nB:b'}), {'options': 'A:a\nB:b'})
        for kind, rules in [
            (FieldType.select, {}),
            (FieldType.multi_select, {'options': 'A:a\nB:a'}),
            (FieldType.text, {'pattern': '('}),
            (FieldType.text, {'pattern': 'a' * 300}),
            (FieldType.text, {'min_length': 5, 'max_length': 2}),
            (FieldType.number, {'min': 5, 'max': 1}),
        ]:
            with self.subTest(kind=kind, rules=rules), self.assertRaises(ParameterError):
                check_definition(kind, rules)

    def test_names_cannot_be_ansible_variables(self) -> None:
        self.assertEqual(check_var_name('port'), 'port')
        for name in ['ansible_host', 'jms_ansible_user', 'ANSIBLE_x', '1abc', 'a-b', '']:
            with self.subTest(name=name), self.assertRaises(ParameterError):
                check_var_name(name)

    def test_run_values_use_defaults_and_report_every_error(self) -> None:
        variables = [
            var('n', FieldType.number, default_value='3'),
            var('flag', FieldType.bool),
            var('token', FieldType.secret, secret_default='s3cr3t-value', required=True),
            var('name', required=True),
        ]
        parameters, secrets = resolve_run_parameters(variables, {'name': 'web', 'flag': 'yes'})
        self.assertEqual(parameters, {'jms_n': 3, 'jms_flag': True, 'jms_token': SECRET_MASK, 'jms_name': 'web'})
        self.assertEqual(secrets, {'jms_token': 's3cr3t-value'})

        with self.assertRaises(ParameterError) as caught:
            resolve_run_parameters(variables, {'n': 'x'})
        self.assertEqual(set(caught.exception.args[0]), {'n', 'name'})

    def test_values_given_at_run_time_replace_the_secret_default(self) -> None:
        variables = [var('token', FieldType.secret, secret_default='default-1')]
        _params, secrets = resolve_run_parameters(variables, {'token': 'typed-2'})
        self.assertEqual(secrets, {'jms_token': 'typed-2'})
        _params, secrets = resolve_run_parameters(variables, {'token': SECRET_MASK})
        self.assertEqual(secrets, {'jms_token': 'default-1'})

    def test_undefined_values_stay_text_and_ansible_names_are_rejected(self) -> None:
        parameters, _ = resolve_run_parameters([], {'extra': {'a': 1}, 'jms_x': None})
        self.assertEqual(parameters, {'jms_extra': '{"a": 1}', 'jms_x': ''})
        with self.assertRaises(ParameterError):
            resolve_run_parameters([], {'ansible_host': 'evil'})

    def test_values_in_command_lines(self) -> None:
        self.assertEqual(render_arg_value(True), 'true')
        self.assertEqual(render_arg_value(['a', 'b']), 'a,b')
        self.assertEqual(render_arg_value(None), '')
        self.assertEqual(render_arg_value(3), '3')


class SecretMaskingTests(SimpleTestCase):
    def test_masker_replaces_secrets_in_text_and_data(self) -> None:
        masker = SecretMasker(['pa"ss-1234', 'abc'])
        self.assertEqual(masker.text('x pa"ss-1234 y'), f'x {SECRET_MASK} y')
        self.assertEqual(masker.data({'cmd': 'echo pa\\"ss-1234', 'n': 1}), {'cmd': f'echo {SECRET_MASK}', 'n': 1})
        # Very short values are not masked: they would hide ordinary words.
        self.assertEqual(masker.text('abc'), 'abc')
        self.assertFalse(SecretMasker([]))

    def test_task_log_and_worker_output_are_masked(self) -> None:
        cb = TaskLogCallback('masked-task')
        cb.masker = SecretMasker(['top-secret'])
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'task.log'
            with patch('ops.ansible.callback.get_ansible_task_log_path', return_value=path):
                cb.write_task_output('token=top-secret')
                cb.close()
            self.assertEqual(path.read_text(), f'token={SECRET_MASK}\n')

        buffer = io.StringIO()
        with patch.object(sys, 'stdout', buffer):
            with masking_output(SecretMasker(['top-secret'])):
                print('echo top-secret')
            print('after top-secret')
        self.assertEqual(buffer.getvalue(), f'echo {SECRET_MASK}\nafter top-secret\n')


class VariableSerializerTests(SimpleTestCase):
    def validate(self, data: dict, instance: Variable | None = None) -> dict:
        serializer = VariableSerializer(instance, data=data, partial=instance is not None)
        serializer.fields.pop('creator')
        self.assertTrue(serializer.is_valid(), serializer.errors)
        return dict(serializer.validated_data)

    def test_typed_defaults_and_rules_are_stored(self) -> None:
        data = self.validate({'name': 'Count', 'var_name': 'count', 'type': 'number', 'default_value': 4,
                              'rules': {'min': 1, 'max': 8}})
        self.assertEqual((data['default_value'], data['extra_args']), ('4', {'integer': True, 'min': 1, 'max': 8}))
        data = self.validate({'name': 'Envs', 'var_name': 'envs', 'type': 'multi_select',
                              'extra_args': 'Prod:prod\nTest:test', 'default_value': ['test'], 'group': 'Target'})
        self.assertEqual((data['default_value'], data['group']), ('["test"]', 'Target'))
        # Older clients send the default per type.
        data = self.validate({'name': 'Host', 'var_name': 'host', 'type': 'text', 'text_default_value': 'web'})
        self.assertEqual(data['default_value'], 'web')

    def test_invalid_definitions_are_rejected(self) -> None:
        for data in [
            {'name': 'X', 'var_name': 'ansible_user', 'type': 'text'},
            {'name': 'X', 'var_name': 'x', 'type': 'number', 'default_value': 'abc'},
            {'name': 'X', 'var_name': 'x', 'type': 'select', 'extra_args': ''},
            {'name': 'X', 'var_name': 'x', 'type': 'text', 'rules': {'pattern': '['}},
        ]:
            serializer = VariableSerializer(data=data)
            serializer.fields.pop('creator')
            with self.subTest(data=data):
                self.assertFalse(serializer.is_valid())

    def test_secret_defaults_are_write_only_and_kept_when_not_sent(self) -> None:
        data = self.validate({'name': 'Token', 'var_name': 'token', 'type': 'secret',
                              'secret_default': 'abc-123', 'default_value': 'leak'})
        self.assertEqual((data['secret_default'], data['default_value']), ('abc-123', ''))

        variable = var('token', FieldType.secret, secret_default='abc-123')
        data = self.validate({'tips': 'changed'}, instance=variable)
        self.assertNotIn('secret_default', data)
        data = self.validate({'clear_secret_default': True}, instance=variable)
        self.assertIsNone(data['secret_default'])

        output = VariableSerializer(variable).data
        self.assertNotIn('secret_default', output)
        self.assertTrue(output['has_secret_default'])
        self.assertIsNone(output['form_data']['default'])
        self.assertTrue(output['form_data']['has_default'])

    def test_run_form_fields_follow_the_types(self) -> None:
        serializer = VariableFormDataSerializer()
        for variable in [
            var('count', FieldType.number, extra_args={'min': 1, 'integer': True}),
            var('flag', FieldType.bool),
            var('envs', FieldType.multi_select, extra_args={'options': 'A:a'}),
            var('token', FieldType.secret, secret_default='x', required=True),
        ]:
            serializer._add_field(variable.form_data)
        fields = serializer.fields
        self.assertEqual(type(fields['count']).__name__, 'IntegerField')
        self.assertEqual(type(fields['flag']).__name__, 'BooleanField')
        self.assertEqual(type(fields['envs']).__name__, 'MultipleChoiceField')
        self.assertTrue(fields['token'].write_only)
        # A stored default lets the run leave the secret empty.
        self.assertFalse(fields['token'].required)


class ParameterRunAPITests(WorkspaceScopeTestCase):
    executions_url = '/api/v1/ops/job-executions/'

    def setUp(self) -> None:
        super().setUp()
        self.run_task = self.enterContext(patch('ops.api.job.run_ops_job_execution'))
        self.job = self.make_job(self.bob, self.team, args='echo {{ jms_count }} {{ jms_envs }} {{ jms_token }}')
        Variable.objects.bulk_create([
            Variable(job_template=self.job, name='Count', var_name='count', type='number',
                     extra_args={'integer': True, 'min': 1, 'max': 9}, default_value='2'),
            Variable(job_template=self.job, name='Envs', var_name='envs', type='multi_select',
                     extra_args={'options': 'Prod:prod\nTest:test'}),
            Variable(job_template=self.job, name='Token', var_name='token', type='secret', required=True),
        ])
        publish(self.job, self.bob)

    def run_job(self, parameters: dict):
        return self.client.post(self.executions_url, {'job': str(self.job.id), 'parameters': parameters},
                                format='json')

    def test_short_script_references_only_expand_declared_names_once(self) -> None:
        self.job.args = (
            'echo {{count}} {{ jms_count }} {{ envs }} {{ token }} "$HOME" '
            '{{ username }} {{ job_id }} {{ unknown }} {{ count + 1 }}'
        )
        self.job.save()
        publish(self.job, self.bob)
        self.use(self.dave, self.team, JOB_PERMS)
        response = self.run_job({'count': 5, 'envs': ['test'], 'token': '{{ count }}'})
        self.assertEqual(response.status_code, 201, response.data)
        execution = JobExecution.objects.get(id=response.data['task_id'])
        self.assertEqual(execution.rendered_args, (
            'echo 5 5 test {{ count }} "$HOME" {{ username }} {{ job_id }} {{ unknown }} {{ count + 1 }}'
        ))
        self.assertNotIn('count', execution.runner_extra_vars)
        self.assertNotIn('{{ count }}', execution.secret_masker.text(execution.rendered_args))

    def test_runs_validate_values_and_keep_secrets_out_of_parameters(self) -> None:
        self.use(self.dave, self.team, JOB_PERMS)
        response = self.run_job({'count': 20, 'envs': ['dev']})
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(set(response.data['parameters']), {'count', 'envs', 'token'})

        response = self.run_job({'count': '5', 'envs': ['test'], 'token': 'tok-12345'})
        self.assertEqual(response.status_code, 201, response.data)
        execution = JobExecution.objects.get(id=response.data['task_id'])
        self.assertEqual(execution.parameters,
                         {'jms_count': 5, 'jms_envs': ['test'], 'jms_token': SECRET_MASK})
        detail = self.client.get(f'{self.executions_url}{execution.id}/')
        self.assertEqual(detail.data['parameters']['jms_token'], SECRET_MASK)
        self.assertNotIn('secret_parameters', detail.data)
        self.assertNotIn('tok-12345', str(detail.content))
        self.assertEqual(execution.secret_parameters, {'jms_token': 'tok-12345'})
        self.assertEqual(execution.extra_vars['jms_token'], 'tok-12345')
        self.assertEqual(execution.rendered_args, 'echo 5 test tok-12345')
        # Finishing the run drops the secret values.
        execution.status = 'success'
        execution.finish_task()
        execution.refresh_from_db()
        self.assertIsNone(execution.secret_parameters)

        detail = self.client.get(f'{self.executions_url}{execution.id}/').data
        self.assertEqual(detail['rerun']['secrets'], [{'var_name': 'token', 'name': 'Token', 'required': True}])

    def test_retry_asks_again_for_secrets_given_at_run_time(self) -> None:
        execution = JobExecution.objects.create(
            job_template=self.job, creator=self.bob, status='failed', org_id=self.org.id,
            parameters={'jms_count': 4, 'jms_envs': ['prod'], 'jms_token': SECRET_MASK},
        )
        self.use(self.dave, self.team, JOB_PERMS)
        url = f'{self.executions_url}{execution.id}/retry/'
        response = self.client.post(url, {'scope': 'all'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('token', response.data['parameters'])

        response = self.client.post(url, {'scope': 'all', 'secrets': {'token': 'again-999'}}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        retry = JobExecution.objects.get(id=response.data['id'])
        self.assertEqual(retry.parameters, {'jms_count': 4, 'jms_envs': ['prod'], 'jms_token': SECRET_MASK})
        self.assertEqual(retry.secret_parameters, {'jms_token': 'again-999'})

        # With a stored default the retry needs nothing.
        Variable.objects.filter(job_template=self.job, var_name='token').update(secret_default='kept-default')
        response = self.client.post(url, {'scope': 'all'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(JobExecution.objects.get(id=response.data['id']).secret_parameters,
                         {'jms_token': 'kept-default'})

    def test_results_and_errors_are_masked(self) -> None:
        execution = JobExecution.objects.create(
            job_template=self.job, creator=self.bob, org_id=self.org.id,
            parameters={'jms_token': SECRET_MASK}, secret_parameters={'jms_token': 'tok-12345'},
        )
        execution.set_error('failed: echo tok-12345')
        execution.refresh_from_db()
        self.assertEqual(execution.summary['error'], f'failed: echo {SECRET_MASK}')
        self.assertIsNone(execution.secret_parameters)

    def test_extra_vars_stay_literal(self) -> None:
        execution = JobExecution(job_template=self.job, parameters={'jms_x': "{{ lookup('pipe', 'id') }}"})
        execution.job_version = self.job.version
        self.assertNotIn("{{ lookup", execution.runner_extra_vars['jms_x'])
        self.assertEqual(execution.extra_vars['jms_x'], "{{ lookup('pipe', 'id') }}")
