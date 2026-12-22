from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

from django.test import SimpleTestCase

from assets.automations.base.manager import BaseManager, BasePlaybookManager, PlaybookCallback, PlaybookPrepareMixin
from assets.automations.methods import automation_params_serializer, get_platform_automation_methods
from assets.models import PlatformAutomation, PlatformPackage
from ops.ansible import SuperPlaybookRunner


class ReportDeliveryTests(SimpleTestCase):
    def test_report_reuses_and_closes_one_connection(self) -> None:
        manager = Mock(spec=BaseManager)
        manager.execution = SimpleNamespace(recipients=[
            SimpleNamespace(email='one@example.org', lang='en'),
            SimpleNamespace(email='two@example.org', lang='en'),
        ])
        manager.gen_report.return_value = '<p>Example</p>'
        with (
            patch('assets.automations.base.manager.get_email_connection') as connect,
            patch('assets.automations.base.manager.deliver_mail') as send,
            patch('premailer.transform', return_value='report'),
        ):
            BaseManager.send_report_if_need(manager)
        connect.assert_called_once_with()
        self.assertEqual([call.args[2] for call in send.call_args_list], [
            ['one@example.org'], ['two@example.org'],
        ])
        for call in send.call_args_list:
            self.assertIs(call.kwargs['connection'], connect.return_value)
        connect.return_value.close.assert_called_once_with()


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

    def test_worker_and_api_share_the_serializer_without_exposing_manifest_params(self) -> None:
        from assets.api.platform import PlatformAutomationMethodsApi

        method: dict = {
            'id': 'ping_custom', 'name': 'Custom ping',
            'params': [{'type': 'choice', 'name': 'mode', 'choices': ['fast', 'slow'], 'default': 'fast'}],
        }
        self.manager.params = {}
        self.manager.method_id_meta_mapper = {'ping_custom': method}
        automation = PlatformAutomation(ping_method='ping_custom')
        self.assertEqual(self.manager.get_params(automation, 'ping'), {'mode': 'fast'})
        self.manager.params = {'ping_custom': {'mode': 'slow'}}
        self.assertEqual(self.manager.get_params(automation, 'ping'), {'mode': 'slow'})
        self.manager.params = {'ping_custom': {'mode': 'unsupported'}}
        host = self.manager.host_callback({}, automation=automation)
        self.assertIn('mode', host['error'])
        self.assertNotIn('unsupported', host['error'])
        self.assertEqual(method['params'][0]['choices'], ['fast', 'slow'])

        view = PlatformAutomationMethodsApi()
        with patch.object(view, 'automation_methods', return_value=[method, {'id': 'plain'}]):
            fields = view.generate_serializer_fields()
        self.assertIsNone(fields['plain'])
        field = fields['ping_custom']
        if field is None:
            self.fail('Missing custom ping parameters')
        self.assertIs(type(field), method['params_serializer'])
        self.assertEqual(list(field.fields), ['mode'])


class AutomationParameterTests(SimpleTestCase):
    def test_loaders_defer_fields_but_package_validation_still_builds_them(self) -> None:
        with TemporaryDirectory() as root:
            action = Path(root) / 'automations' / 'ping'
            action.mkdir(parents=True)
            (action / 'main.yml').touch()
            (action / 'manifest.yml').write_text(
                'id: ping_custom\nname: Ping\nmethod: ping\ncategory: host\ntype: [linux]\n'
                'params_serializer: ignored\nparams: [{name: count, type: int, default: 1}]\n',
                encoding='utf8',
            )
            with patch('common.serializers.dynamic.create_serializer_class') as build:
                builtin, = get_platform_automation_methods(root)
                package, = PlatformPackage.load_automation_methods(root)
                build.assert_not_called()
                self.assertNotIn('params_serializer', builtin)
                self.assertNotIn('params_serializer', package)
                PlatformPackage.validate_automation_methods(root)
                build.assert_called_once_with('PingCustomSerializer', package['params'])

    def test_concurrent_first_use_shares_one_class_per_localized_manifest(self) -> None:
        from common.serializers.dynamic import create_serializer_class

        method = {'id': 'ping', 'params': [{'type': 'str', 'name': 'text', 'label': 'Text'}]}
        fresh = {'id': 'ping', 'params': [{'type': 'str', 'name': 'text', 'label': 'New'}]}
        with patch('common.serializers.dynamic.create_serializer_class', wraps=create_serializer_class) as build:
            with ThreadPoolExecutor(max_workers=4) as pool:
                classes = list(pool.map(automation_params_serializer, [method] * 8))
            self.assertIsNotNone(classes[0])
            self.assertTrue(all(cls is classes[0] for cls in classes))
            build.assert_called_once()
            self.assertIsNot(automation_params_serializer(fresh), classes[0])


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
