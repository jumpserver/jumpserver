import json
import os
import socket
import types
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, PropertyMock, patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory

from ops.ansible.callback import DefaultCallback
from ops.ansible.interface import RunnerInterface
from ops.ansible.runners.native import AnsibleNativeRunner
from ops.api.job import ClassifiedHostsAPI
from ops.models.job import JobExecution
from ops.signal_handlers import job_execution_stop_pub_sub


class NativeJobStopTests(SimpleTestCase):
    def test_callback_write_pid_writes_atomic_host_scoped_json_and_caches(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            callback = DefaultCallback()
            callback.private_data_dir = tmp_dir
            with patch('os.replace', wraps=os.replace) as replace_mock:
                callback.write_pid(4321)
                callback.write_pid(4321)
                replace_mock.assert_called_once()
            pid_file = Path(tmp_dir) / 'local.pid'
            payload = json.loads(pid_file.read_text(encoding='utf-8'))
            self.assertEqual(payload, {
                'backend': 'native',
                'pid': 4321,
                'host': socket.gethostname(),
                'worker_pid': os.getpid(),
                'private_data_dir': tmp_dir,
            })
            self.assertEqual(list(Path(tmp_dir).glob('.local.pid.*.tmp')), [])

    def test_job_execution_stop_parses_json_and_legacy_int(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            execution = JobExecution()
            expected = {'backend': 'native', 'pid': 99, 'host': 'pod-a', 'worker_pid': 12}
            (Path(tmp_dir) / 'local.pid').write_text(json.dumps(expected), encoding='utf-8')
            with (
                patch.object(JobExecution, 'private_dir', new_callable=PropertyMock, return_value=tmp_dir),
                patch.object(job_execution_stop_pub_sub, 'publish') as publish_mock,
                patch.object(execution, 'set_error'),
            ):
                execution.stop()
                publish_mock.assert_called_once_with(expected)

            (Path(tmp_dir) / 'local.pid').write_text('77\n', encoding='utf-8')
            with (
                patch.object(JobExecution, 'private_dir', new_callable=PropertyMock, return_value=tmp_dir),
                patch.object(job_execution_stop_pub_sub, 'publish') as publish_mock,
                patch.object(execution, 'set_error'),
            ):
                execution.stop()
                publish_mock.assert_called_once_with(77)

    def test_runner_interface_kill_process_filters_host_and_worker_pid(self) -> None:
        iface = RunnerInterface(runner_type=AnsibleNativeRunner)
        with patch('ops.ansible.runners.native.kill_ansible_ssh_process') as kill_mock:
            iface.kill_process({'backend': 'native', 'pid': 123, 'host': 'other-pod', 'worker_pid': os.getpid()})
            kill_mock.assert_not_called()

            iface.kill_process({'backend': 'native', 'pid': 123, 'host': socket.gethostname(), 'worker_pid': os.getpid() + 1})
            kill_mock.assert_not_called()

            iface.kill_process({'backend': 'native', 'pid': True, 'host': socket.gethostname(), 'worker_pid': os.getpid()})
            kill_mock.assert_not_called()

            iface.kill_process({'backend': 'native', 'pid': 123, 'host': socket.gethostname(), 'worker_pid': os.getpid()})
            kill_mock.assert_called_once_with(123)

            kill_mock.reset_mock()
            iface.kill_process(456)
            kill_mock.assert_called_once_with(456)


class ClassifiedHostsTempDirTests(SimpleTestCase):
    def test_post_uses_temporary_directory_and_cleans_up(self) -> None:
        captured_dirs: list[str] = []

        def fake_get_classified_hosts(tmp_dir: str) -> dict[str, list[object]]:
            captured_dirs.append(tmp_dir)
            self.assertTrue(os.path.isdir(tmp_dir))
            (Path(tmp_dir) / 'hosts').write_text('localhost\n', encoding='utf-8')
            return {'linux': []}

        django_request = APIRequestFactory().post('/api/v1/ops/classified-hosts/', {}, format='json')
        view = ClassifiedHostsAPI()
        request = view.initialize_request(django_request)
        setattr(request, '_user', types.SimpleNamespace(id='u1', is_authenticated=True))
        view.request = request
        fake_inventory = Mock()
        fake_inventory.get_classified_hosts.side_effect = fake_get_classified_hosts

        with (
            patch('ops.api.job.Asset.objects.filter') as filter_mock,
            patch('ops.api.job.JMSPermedInventory', return_value=fake_inventory),
        ):
            filter_mock.return_value.all.return_value = []
            response = view.post(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(captured_dirs), 1)
        self.assertFalse(os.path.exists(captured_dirs[0]))
