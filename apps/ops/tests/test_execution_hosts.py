from unittest.mock import patch

from django.test import SimpleTestCase

from ops.ansible.callback import DefaultCallback
from ops.parameters import SecretMasker
from ops.ansible.host_events import (
    MAX_FAILURE_OVERFLOW, MAX_TASKS_PER_HOST, MAX_TEXT, HostEventRecorder, PlayStages, build_host_results,
    exact_host_patterns, inventory_host_map, task_record, truncate,
)
from ops.const import JobHostStatus, JobRetryScope
from ops.models import JobExecution, JobExecutionHost
from ops.run_options import limit_inventory_data
from .test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase

START = '2026-12-23T10:00:00.000000'
END = '2026-12-23T10:00:02.500000'


def event(name, host, task='uptime', res=None, **extra):
    return {
        'event': name,
        'event_data': {
            'host': host, 'remote_addr': host, 'task': task, 'task_action': 'shell',
            'res': res or {}, 'start': START, 'end': END, 'duration': 2.5, **extra,
        },
    }


def stats(**per_key):
    data = {key: {} for key in ('ok', 'changed', 'failures', 'dark', 'skipped', 'rescued', 'ignored')}
    data.update(per_key)
    return {'event': 'playbook_on_stats', 'event_data': data}


def run_callback(events):
    cb = DefaultCallback()
    for item in events:
        cb.event_handler(item)
    return cb


class HostEventTests(SimpleTestCase):
    def test_play_stages_use_wall_time_and_disjoint_results(self) -> None:
        cb = DefaultCallback()
        updates = []
        cb.host_events.stages = PlayStages(updates.append, SecretMasker(['sensitive']).text)
        for item in [
            {'event': 'playbook_on_play_start', 'created': START, 'event_data': {'play': 'Build sensitive'}},
            event('runner_on_ok', 'a', res={'changed': True, 'stdout': 'private'}),
            event('runner_on_ok', 'b', res={'_ansible_no_log': True}),
            event('runner_on_failed', 'b', task='extra', ignore_errors=True),
            {'event': 'playbook_on_play_start', 'created': END, 'event_data': {'play': 'Build sensitive'}},
            event('runner_on_failed', 'a'), event('runner_on_unreachable', 'b'),
            {**stats(), 'created': '2026-12-23T10:00:04Z'},
        ]:
            cb.event_handler(item)
        first, second = cb.summary['stages']
        self.assertEqual([first['duration'], second['duration']], [2.5, 1.5])
        self.assertEqual((first['hosts'], first['tasks']), (2, 2))
        self.assertEqual(first['counts'], {'ok': 1, 'changed': 1, 'ignored': 1})
        self.assertEqual(second['counts'], {'failed': 1, 'unreachable': 1})
        self.assertNotIn('sensitive', str(updates))
        self.assertNotIn('private', str(updates))

    def test_serial_batches_share_one_play_but_identically_named_plays_do_not(self) -> None:
        cb = DefaultCallback()
        cb.host_events.stages = PlayStages(lambda progress: None, str)
        for suffix in ('', '_2'):
            cb.event_handler({'event': 'playbook_on_play_start', 'created': START,
                              'event_data': {'play': 'Deploy', 'play_uuid': 'one' + suffix}})
            cb.event_handler(event('runner_on_ok', 'host' + suffix, task_uuid='step' + suffix))
        cb.event_handler({'event': 'playbook_on_play_start', 'created': END,
                          'event_data': {'play': 'Deploy', 'play_uuid': 'two'}})
        first, second = cb.summary['stages']
        self.assertEqual((first['hosts'], first['tasks'], first['duration']), (2, 1, 2.5))
        self.assertEqual(first['counts'], {'ok': 2})
        self.assertEqual(second['hosts'], 0)

    def test_stage_history_is_bounded_and_independent_of_host_detail_limit(self) -> None:
        cb = DefaultCallback()
        stages = PlayStages(lambda progress: None, str)
        cb.host_events.stages = stages
        start = {'event': 'playbook_on_play_start', 'event_data': {'play': 'one'}}
        cb.event_handler(start)
        for _ in range(MAX_TASKS_PER_HOST + 1):
            cb.event_handler(event('runner_on_skipped', 'a'))
        for _ in range(stages.MAX_STAGES):
            cb.event_handler(start)
        cb.event_handler(stats())
        self.assertEqual(len(cb.summary['stages']), stages.MAX_STAGES)
        self.assertTrue(cb.summary['stages_truncated'])
        self.assertEqual(cb.summary['stages'][0]['counts']['skipped'], MAX_TASKS_PER_HOST + 1)

    def test_callback_collects_per_host_results(self) -> None:
        cb = run_callback([
            {'event': 'runner_on_start', 'event_data': {'host': 'web', 'task': 'uptime', 'start': START}},
            event('runner_on_ok', 'web', res={'changed': True, 'rc': 0, 'stdout': 'up 3 days'}),
            event('runner_on_failed', 'db', res={'rc': 2, 'stderr': 'boom', 'msg': 'non-zero return code'}),
            event('runner_on_unreachable', 'lb', res={'msg': 'Connection refused'}),
            stats(ok={'web': 1}, changed={'web': 1}, failures={'db': 1}, dark={'lb': 1}),
        ])
        inventory = {'web': {'asset_id': 'a1', 'address': '10.0.0.1'}}
        results = {row['host']: row for row in build_host_results(cb.host_events, cb.host_stats, inventory)}

        self.assertEqual(results['web']['status'], 'changed')
        self.assertEqual((results['web']['ok'], results['web']['changed']), (1, 1))
        self.assertEqual(results['web']['asset_id'], 'a1')
        self.assertEqual(results['web']['address'], '10.0.0.1')
        self.assertEqual(results['web']['duration'], 2.5)
        self.assertEqual(results['web']['tasks'][0]['stdout'], 'up 3 days')
        self.assertEqual(results['db']['status'], 'failed')
        self.assertEqual(results['db']['error'], 'uptime: non-zero return code')
        self.assertEqual(results['db']['tasks'][0]['stderr'], 'boom')
        self.assertEqual(results['lb']['status'], 'unreachable')
        self.assertIsNone(results['lb']['asset_id'])

    def test_ignored_failures_do_not_fail_the_host(self) -> None:
        cb = run_callback([
            event('runner_on_failed', 'web', res={'msg': 'tolerated'}, ignore_errors=True),
            event('runner_on_ok', 'web', task='next'),
            stats(ok={'web': 1}, ignored={'web': 1}),
        ])
        [row] = build_host_results(cb.host_events, cb.host_stats, {})
        self.assertEqual(row['status'], 'ok')
        self.assertEqual(row['ignored'], 1)
        self.assertEqual(row['error'], '')
        self.assertEqual([task['status'] for task in row['tasks']], ['ignored', 'ok'])

    def test_hosts_without_stats_are_counted_from_their_tasks(self) -> None:
        # A run that dies before Ansible's recap still reports what each host did.
        cb = run_callback([event('runner_on_failed', 'web', res={'msg': 'boom'})])
        [row] = build_host_results(cb.host_events, cb.host_stats, {})
        self.assertEqual((row['status'], row['failures']), ('failed', 1))

    def test_records_are_bounded(self) -> None:
        recorder = HostEventRecorder()
        data = {'task': 't', 'task_action': 'shell'}
        for _ in range(MAX_TASKS_PER_HOST + 5):
            recorder.record('web', 'ok', data, {'stdout': 'x' * (MAX_TEXT + 10)})
        for _ in range(MAX_FAILURE_OVERFLOW + 5):
            recorder.record('web', 'failed', data, {'msg': 'boom'})
        host = recorder.hosts['web']
        self.assertEqual(len(host['tasks']), MAX_TASKS_PER_HOST + MAX_FAILURE_OVERFLOW)
        self.assertEqual(host['dropped'], 10)
        self.assertTrue(host['tasks'][0]['stdout'].endswith('(truncated, see the full log)'))
        self.assertEqual(host['tasks'][-1]['status'], 'failed')

    def test_no_log_tasks_keep_only_their_outcome(self) -> None:
        record = task_record('failed', {'task': 'secret'}, {'_ansible_no_log': True, 'msg': 'pw=1', 'stdout': 'pw'})
        self.assertEqual((record['msg'], record['stdout'], record['status']), ('', '', 'failed'))

    def test_truncate(self) -> None:
        self.assertEqual(truncate(None), '')
        self.assertEqual(truncate('abc', 5), 'abc')
        self.assertTrue(truncate('abcdef', 3).startswith('abc\n'))

    def test_inventory_map_and_exact_limits(self) -> None:
        data = {'all': {'hosts': {
            'web*1': {'ansible_host': '10.0.0.1', 'jms_asset': {'id': 'a1', 'address': '10.0.0.1'}},
            'web21': {'ansible_host': '10.0.0.2', 'jms_asset': {'id': 'a2', 'address': '10.0.0.2'}},
            'web?': {'ansible_host': '10.0.0.3'},
        }}}
        self.assertEqual(inventory_host_map(data)['web*1'], {'asset_id': 'a1', 'address': '10.0.0.1'})
        self.assertEqual(inventory_host_map(data)['web?']['address'], '10.0.0.3')
        patterns = exact_host_patterns(['web*1', 'web?'])
        self.assertEqual(patterns, ['web[*]1', 'web[?]'])
        limited, dropped = limit_inventory_data(data, patterns)
        self.assertEqual(sorted(limited['all']['hosts']), ['web*1', 'web?'])
        self.assertEqual(dropped, ['web21'])


class ExecutionHostAPITests(WorkspaceScopeTestCase):
    executions_url = '/api/v1/ops/job-executions/'
    hosts_url = '/api/v1/ops/job-execution-hosts/'

    def setUp(self) -> None:
        super().setUp()
        self.run_task = self.enterContext(patch('ops.api.job.run_ops_job_execution'))
        self.job = self.make_job(self.bob, self.team, run_options={'forks': 3})
        self.execution = JobExecution.objects.create(
            job_template=self.job, creator=self.bob, parameters={'jms_name': 'x'},
            run_options={'forks': 3, 'check': True}, status='failed', org_id=self.org.id,
        )
        cb = run_callback([
            event('runner_on_ok', self.web.name, res={'stdout': 'fine'}),
            event('runner_on_failed', 'db*1', res={'msg': 'boom'}),
            event('runner_on_unreachable', 'lb', res={'msg': 'refused'}),
            stats(ok={self.web.name: 1}, failures={'db*1': 1}, dark={'lb': 1}),
        ])
        self.execution.inventory_hosts = {self.web.name: {'asset_id': str(self.web.id), 'address': '10.0.0.1'}}
        self.execution.save_host_results(cb)

    def test_live_stage_progress_and_finished_summary_are_available_on_detail(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        execution = self.job.create_execution(self.bob)
        url = f'{self.executions_url}{execution.pk}/'
        cb = DefaultCallback()
        cb.host_events.stages = PlayStages(execution._save_stages, SecretMasker(['hidden-value']).text)
        cb.event_handler({'event': 'playbook_on_play_start', 'created': START, 'event_data': {'play': 'hidden-value'}})
        progress = self.client.get(url).data['summary']
        self.assertNotIn('hidden-value', str(progress))
        self.assertIsNone(progress['stages'][0]['duration'])
        cb.event_handler(event('runner_on_ok', self.web.name))
        cb.event_handler({**stats(), 'created': END})
        cb.status_handler({'status': 'successful'})
        execution.set_result(cb)
        execution._save_stages(progress)
        result = self.client.get(url).data['summary']['stages'][0]
        self.assertEqual(result['duration'], 2.5)
        self.assertEqual(result['counts'], {'ok': 1})

    def test_timeout_only_marks_hosts_still_waiting_for_a_result(self) -> None:
        cb = run_callback([
            event('runner_on_start', 'done'),
            event('runner_on_ok', 'done', res={'changed': True}),
            event('runner_on_failed', 'failed', res={'msg': 'error'}),
            event('runner_on_start', 'pending'),
            event('runner_on_ok', 'partial'),
            event('runner_on_start', 'partial', task='second'),
        ])
        cb.status_handler({'status': 'timeout'})
        self.execution.set_result(cb)
        hosts = {row.host: row for row in JobExecutionHost.objects.filter(execution=self.execution)}
        self.assertEqual(hosts['done'].status, JobHostStatus.changed)
        self.assertEqual(hosts['failed'].status, JobHostStatus.failed)
        for name in ('pending', 'partial'):
            self.assertEqual(hosts[name].status, JobHostStatus.timeout)
            self.assertIsNone(hosts[name].date_finished)
            self.assertIsNone(hosts[name].duration)
        self.assertEqual(hosts['partial'].ok, 1)
        self.assertEqual(self.execution.failed_host_names(), ['failed'])
        self.use(self.bob, self.team, JOB_PERMS)
        detail = self.client.get(f'{self.executions_url}{self.execution.id}/')
        self.assertEqual(detail.data['status']['value'], 'timeout')
        self.assertEqual(detail.data['host_counts']['timeout'], 2)
        self.assertEqual(detail.data['rerun']['failed_hosts'], 1)

    def test_host_results_are_saved_and_linked_to_assets(self) -> None:
        hosts = {host.host: host for host in JobExecutionHost.objects.filter(execution=self.execution)}
        self.assertEqual(set(hosts), {self.web.name, 'db*1', 'lb'})
        self.assertEqual(getattr(hosts[self.web.name], 'asset_id'), self.web.id)
        self.assertEqual(hosts['db*1'].status, JobHostStatus.failed)
        self.assertEqual(hosts['lb'].status, JobHostStatus.unreachable)
        self.assertEqual(self.execution.failed_host_names(), ['db*1', 'lb'])

    def test_members_list_hosts_by_status_and_others_do_not(self) -> None:
        self.use(self.erin, self.team, ('ops.view_jobexecution',))
        response = self.client.get(self.hosts_url, {'execution': str(self.execution.id), 'status': 'failed,unreachable'})
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data['results'] if isinstance(response.data, dict) else response.data
        self.assertEqual(sorted(row['host'] for row in rows), ['db*1', 'lb'])
        self.assertNotIn('tasks', rows[0])

        response = self.client.get(f'{self.hosts_url}{rows[0]["id"]}/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['tasks'][0]['status'], 'failed')

        response = self.client.get(f'{self.executions_url}{self.execution.id}/')
        self.assertEqual(response.data['host_counts']['failed'], 1)
        self.assertEqual(response.data['host_counts']['ok'], 1)
        # erin only views the team workspace, so she may not start a rerun.
        self.assertEqual(response.data['rerun'], {'all': False, 'failed': False, 'failed_hosts': 2, 'secrets': []})

        self.use(self.dave, self.team, JOB_PERMS)
        response = self.client.get(f'{self.executions_url}{self.execution.id}/')
        self.assertEqual(response.data['rerun'], {'all': True, 'failed': True, 'failed_hosts': 2, 'secrets': []})

        # Outside the team workspace (here: carol's personal one) its executions do not show.
        self.use(self.carol, None, ('ops.view_jobexecution',))
        response = self.client.get(self.hosts_url, {'execution': str(self.execution.id)})
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data['results'] if isinstance(response.data, dict) else response.data
        self.assertEqual(list(rows), [])

    def test_retry_failed_hosts_runs_them_with_the_same_parameters(self) -> None:
        self.use(self.dave, self.team, JOB_PERMS)
        response = self.client.post(f'{self.executions_url}{self.execution.id}/retry/', {}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        retry = JobExecution.objects.get(id=response.data['id'])
        self.assertEqual(retry.retry_of, self.execution)
        self.assertEqual(retry.retry_scope, JobRetryScope.failed)
        self.assertEqual(retry.parameters, {'jms_name': 'x'})
        self.assertEqual(retry.run_options, {'forks': 3, 'check': True})
        self.assertEqual(retry.retry_targets, {'db*1': None, 'lb': None})
        self.assertEqual(retry.creator, self.dave)
        self.assertEqual(str(response.data['retry_of']['id']), str(self.execution.id))

        response = self.client.post(f'{self.executions_url}{self.execution.id}/retry/', {'scope': 'all'},
                                    format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(JobExecution.objects.get(id=response.data['id']).run_options, {'forks': 3, 'check': True})

    def test_retry_matches_asset_identity_and_exact_legacy_names(self) -> None:
        self.use(self.dave, self.team, JOB_PERMS)
        JobExecutionHost.objects.filter(execution=self.execution, host='lb').update(asset=self.db)
        response = self.client.post(f'{self.executions_url}{self.execution.id}/retry/', {}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        retry = JobExecution.objects.get(id=response.data['id'])
        data = {'all': {'hosts': {
            'lb': {'jms_asset': {'id': str(self.web.id)}},
            'renamed': {'jms_asset': {'id': str(self.db.id)}},
            'successful': {'jms_asset': {'address': 'db*1'}, 'ansible_host': 'lb'},
            'db*1': {}, 'DB*1': {}, 'db01': {},
        }, 'children': {'group': {'hosts': {'renamed': {}, 'successful': {}}}}}}
        limited, _ = limit_inventory_data(data, [], retry_targets=retry.retry_targets)
        self.assertEqual(set(limited['all']['hosts']), {'renamed', 'db*1'})
        self.assertEqual(set(limited['all']['children']['group']['hosts']), {'renamed'})
        limited, _ = limit_inventory_data(data, ['successful'], retry_targets=retry.retry_targets)
        self.assertEqual(limited['all']['hosts'], {})
        limited, _ = limit_inventory_data(data, [], retry_targets={})
        self.assertEqual(limited['all']['hosts'], {})

    def test_deleting_a_template_preserves_team_history_and_hosts(self) -> None:
        self.job.delete()
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.workspace_id, self.team.pk)
        detail = f'{self.executions_url}{self.execution.id}/'
        for user in (self.bob, self.dave):
            self.use(user, self.team, JOB_PERMS)
            response = self.client.get(detail)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertIsNone(response.data['job'])
            self.assertEqual(len(self.client.get(self.hosts_url).data), 3)
            task = self.client.get(f'/api/v1/ops/job-execution/task-detail/{self.execution.id}/')
            self.assertEqual(task.status_code, 200, task.data)
        self.use(self.bob, None, JOB_PERMS)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(list(self.client.get(self.hosts_url).data), [])

    def test_retry_needs_failed_hosts_and_the_run_role(self) -> None:
        JobExecutionHost.objects.filter(execution=self.execution).exclude(status=JobHostStatus.ok).delete()
        self.use(self.dave, self.team, JOB_PERMS)
        response = self.client.post(f'{self.executions_url}{self.execution.id}/retry/', {}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

        self.use(self.erin, self.team, JOB_PERMS)
        response = self.client.post(f'{self.executions_url}{self.execution.id}/retry/', {'scope': 'all'},
                                    format='json')
        self.assertEqual(response.status_code, 403, response.data)

    def test_old_executions_retry_from_their_summary(self) -> None:
        JobExecutionHost.objects.filter(execution=self.execution).delete()
        self.execution.summary = {'ok': [self.web.name], 'failures': {'db': 'boom'}, 'dark': {}}
        self.execution.save(update_fields=['summary'])
        self.assertEqual(self.execution.failed_host_names(), ['db'])
