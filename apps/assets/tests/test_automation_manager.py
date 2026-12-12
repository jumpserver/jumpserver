from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

from django.test import SimpleTestCase

from assets.automations.base.manager import BasePlaybookManager, PlaybookCallback, PlaybookPrepareMixin
from ops.ansible import SuperPlaybookRunner


class DummyPlaybookPrepareManager(PlaybookPrepareMixin):
    @classmethod
    def method_type(cls):
        return 'ping'


class PlaybookPrepareMixinTestCase(SimpleTestCase):
    def setUp(self):
        self.manager = object.__new__(DummyPlaybookPrepareManager)
        self.manager.method_id_meta_mapper = {}
        self.manager.summary = {'error_assets': 0}
        self.manager.result = {'error_assets': []}
        self.manager.print_log = lambda *args, **kwargs: None
        self.platform = SimpleNamespace(automation=SimpleNamespace(
            ansible_enabled=True,
            ping_enabled=True,
            ping_method='ping_custom',
        ))

    @patch('assets.const.AllTypes.reload_automation_methods')
    def test_refreshes_method_cache_when_configured_method_is_missing(
        self, reload_methods,
    ):
        reload_methods.return_value = [{
            'id': 'ping_custom',
            'method': 'ping',
        }]

        enabled = self.manager.check_automation_enabled(
            self.platform, ['asset'],
        )

        self.assertTrue(enabled)
        self.assertIn('ping_custom', self.manager.method_id_meta_mapper)
        reload_methods.assert_called_once_with()

    @patch('assets.const.AllTypes.reload_automation_methods', return_value=[])
    def test_reports_unavailable_method_after_cache_refresh(self, _reload):
        enabled = self.manager.check_automation_enabled(
            self.platform, ['asset'],
        )

        self.assertFalse(enabled)
        self.assertEqual(self.manager.summary['error_assets'], 1)
        self.assertEqual(self.manager.result['error_assets'], ['asset'])


class PlaybookBatchResultTest(SimpleTestCase):
    def test_indexes_results_once_and_dispatches_each_host(self) -> None:
        manager = Mock(spec=BasePlaybookManager)
        callback = PlaybookCallback()
        callback.runner_on_ok({}, 'online', 'probe', {'stdout': 'ready'})
        callback.runner_on_failed({}, 'failed', 'probe', {'msg': 'denied'})
        callback.runner_on_unreachable({}, 'offline', 'probe', {'msg': 'timeout'})
        callback.runner_on_skipped({}, 'skipped', 'probe')
        callback.playbook_on_stats({})
        results = callback.host_results

        with patch.object(PlaybookCallback, 'host_results', new_callable=PropertyMock) as index:
            index.return_value = results
            BasePlaybookManager.on_runner_success(manager, Mock(spec=SuperPlaybookRunner), callback)

        index.assert_called_once_with()
        manager._on_host_success.assert_called_once_with('online', results['online'], ['online'])
        self.assertEqual(manager._on_host_error.call_count, 2)
        for category, host in [('failures', 'failed'), ('dark', 'offline')]:
            manager._on_host_error.assert_any_call(host, results[host], callback.summary[category])

    def test_drops_raw_events_after_outcome_handlers(self) -> None:
        for outcome in ('success', 'failed', 'canceled'):
            with self.subTest(outcome=outcome):
                callback = PlaybookCallback()
                callback.runner_on_failed({}, 'host', 'probe', {'msg': 'denied'})
                callback.playbook_on_stats({})
                callback.status = 'canceled' if outcome == 'canceled' else 'success'
                runner = Mock(spec=SuperPlaybookRunner)
                runner.cb = callback
                runner.run.return_value = callback
                if outcome == 'failed':
                    runner.run.side_effect = OSError('runner failed')

                manager = Mock(spec=BasePlaybookManager)
                manager.get_runners.return_value = [(runner, {})]
                manager.is_celery_task_revoked.return_value = False
                manager.is_task_deadline_exceeded.return_value = False
                manager.get_runner_kwargs.return_value = {}
                manager.interruption_reason = ''
                manager.task_timed_out = False
                manager.format_waiting_host_groups.return_value = ''
                handler = {
                    'success': manager.on_runner_success,
                    'failed': manager.on_runner_failed,
                    'canceled': manager.on_runner_incomplete,
                }[outcome]
                consumed = []
                completed_batch_results = []

                def consume(*args: object, **kwargs: object) -> None:
                    consumed.append(callback.result['failures']['host']['probe']['res'])

                def record_progress(completed: int, total: int, current: int | None = None) -> None:
                    if completed:
                        completed_batch_results.append(bool(callback.result))

                handler.side_effect = consume
                manager.update_batch_progress.side_effect = record_progress
                with patch('assets.automations.base.manager.SSHTunnelManager') as tunnels, \
                        patch('assets.automations.base.manager.safe_atomic_db_connection', nullcontext):
                    tunnels.return_value.get_gateway_errors.return_value = {}
                    BasePlaybookManager.do_run(manager)

                handler.assert_called_once()
                self.assertEqual(consumed, [{'msg': 'denied'}])
                self.assertEqual(callback.result, {})
                self.assertEqual(completed_batch_results, [] if outcome == 'canceled' else [False])
                self.assertIn('host', callback.summary['failures'])
                tunnels.return_value.local_gateway_clean.assert_called_once_with(runner)
