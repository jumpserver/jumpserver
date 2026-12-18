import io
import json
import os
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import call, patch

from utils import service_supervisor as supervisor


class SupervisorCheckTests(TestCase):
    def test_status_uses_the_running_worker_node_for_its_heartbeat(self) -> None:
        for name, node in [
            ('celery_default', 'celery'),
            ('celery_default', 'celery,notifications'),
            ('celery_combine', 'ansible,celery,notifications'),
        ]:
            with self.subTest(node=node), TemporaryDirectory() as tmp:
                service = dict(name=name, cmd=['worker', '-n', node + '@test'], started_at=100)
                instance = supervisor.Supervisor([service])
                instance.children = [(service, SimpleNamespace(pid=101, returncode=None))]
                with patch.object(instance, 'reap'):
                    processes = json.loads(instance.control('status', 'celery'))
                path = Path(tmp, 'worker_heartbeat_' + node)
                path.touch()
                with (
                    patch.object(supervisor, 'Path', return_value=Path(tmp)),
                    patch.object(supervisor.time, 'time', return_value=110),
                    patch('sys.stdout', new_callable=io.StringIO) as output,
                ):
                    os.utime(path, (108, 108))
                    self.assertEqual(supervisor.print_status(processes), 0)
                    self.assertIn('2s ago', output.getvalue())
                    os.utime(path, (99, 99))
                    supervisor.print_status(processes)
                    self.assertIn('unavailable', output.getvalue())

    def test_probe_requires_a_fresh_heartbeat_for_each_worker_in_a_layout(self) -> None:
        layouts = [
            ('ansible', 'celery', 'notifications'),
            ('ansible,celery', 'notifications'),
            ('ansible', 'celery,notifications'),
            ('ansible,celery,notifications',),
        ]
        script = Path(__file__).with_name('check_celery.sh').read_text()
        script = script.replace('/tmp/worker_heartbeat_', './worker_heartbeat_')
        for layout in layouts:
            with self.subTest(layout=layout), TemporaryDirectory() as tmp:
                paths = {q: Path(tmp, 'worker_heartbeat_' + q) for names in layouts for q in names}
                for path in paths.values():
                    path.touch()
                    os.utime(path, (1, 1))
                for node in layout:
                    paths[node].touch()
                subprocess.run(['bash', '-c', script], cwd=tmp, check=True)
                for node in layout:
                    os.utime(paths[node], (1, 1))
                    self.assertEqual(subprocess.run(['bash', '-c', script], cwd=tmp).returncode, 1)
                    paths[node].touch()

    def test_only_paired_scheduler_and_worker_inherit_a_private_channel(self) -> None:
        for names, paired in [
            (['beat', 'celery_combine', 'gunicorn'], {'beat', 'celery_combine'}),
            (['celery_ansible', 'celery_default', 'beat'], {'beat', 'celery_default'}),
            (['gunicorn', 'celery_default', 'celery_ansible'], set()),
            (['gunicorn', 'celery_combine'], set()),
            (['beat'], set()),
            (['celery_default'], set()),
        ]:
            with (
                self.subTest(names=names), TemporaryDirectory() as tmp,
                patch.dict(os.environ, DJANGO_SETTINGS_MODULE='jumpserver.settings'),
                patch.object(supervisor.subprocess, 'Popen') as launch,
            ):
                services = [
                    dict(name=n, cmd=[n], cwd=tmp, log_path=Path(tmp, n + '.log'), pid_path=Path(tmp, n + '.pid'))
                    for n in names
                ]
                supervisor.Supervisor(services).start(services)
                fds = set()
                for name, call in zip(names, launch.call_args_list, strict=True):
                    env = call.kwargs['env'] or {}
                    if name in paired:
                        fd = int(env['JMS_BEAT_PUBLISH_FD'])
                        self.assertEqual(call.kwargs['pass_fds'], (fd,))
                        fds.add(fd)
                    else:
                        self.assertNotIn('JMS_BEAT_PUBLISH_FD', env)
                        self.assertEqual(call.kwargs['pass_fds'], ())
                self.assertEqual(len(fds), len(paired))
                for fd in fds:
                    with self.assertRaises(OSError):
                        os.fstat(fd)

    def test_merged_core_owns_control_socket_with_or_without_beat_process(self) -> None:
        for names, merged in [
            (['gunicorn', 'celery_default', 'celery_ansible'], True),
            (['gunicorn', 'celery_combine'], True),
            (['gunicorn', 'celery_combine', 'beat'], True),
            (['celery_default', 'celery_ansible'], False),
            (['gunicorn'], False),
        ]:
            with (
                self.subTest(names=names), TemporaryDirectory() as tmp,
                patch.object(supervisor, 'CONTROL_PATH', Path(tmp, 'control.sock')),
                patch.object(supervisor.signal, 'signal'),
                patch.object(supervisor.Supervisor, 'become_subreaper'),
                patch.object(supervisor.Supervisor, 'stop'),
            ):
                instance = supervisor.Supervisor([{'name': name} for name in names])
                instance.stopping = True
                with patch.object(instance, 'start') as launch:
                    observed = []
                    launch.side_effect = lambda services: observed.append(supervisor.CONTROL_PATH.is_socket())
                    self.assertEqual(instance.run(), 0)
                    self.assertEqual(observed, [merged])
                self.assertFalse(supervisor.CONTROL_PATH.exists())

    def test_only_managed_celery_children_skip_repeated_checks(self) -> None:
        with TemporaryDirectory() as tmp, patch.object(supervisor.subprocess, 'Popen') as launch:
            names = ['celery_default', 'celery_ansible', 'celery_combine', 'beat', 'gunicorn']
            services = [
                dict(name=name, cmd=[name], cwd=tmp, log_path=Path(tmp, name + '.log'), pid_path=Path(tmp, name + '.pid'))
                for name in names
            ]
            original = os.environ.get('CELERY_SKIP_CHECKS')
            supervisor.Supervisor(services).start(services)
            self.assertEqual(launch.call_count, len(names))
            for name, call in zip(names, launch.call_args_list):
                env = call.kwargs['env']
                if name == 'gunicorn':
                    self.assertIsNone(env)
                else:
                    self.assertEqual(env['CELERY_SKIP_CHECKS'], '1')
            self.assertEqual(os.environ.get('CELERY_SKIP_CHECKS'), original)

    def test_failed_check_prevents_stopping_live_workers(self) -> None:
        with (
            patch.object(supervisor.subprocess, 'run') as run,
            patch.object(supervisor.socket, 'socket') as socket,
        ):
            run.return_value.returncode = 1
            self.assertEqual(supervisor.request_control('restart', 'celery'), 1)
            run.assert_called_once_with(
                [supervisor.sys.executable, 'manage.py', 'check'], cwd=supervisor.BASE_DIR / 'apps',
            )
            socket.return_value.__enter__.return_value.connect.assert_not_called()

    def test_only_celery_start_and_restart_require_a_new_check(self) -> None:
        for action, target, checks in [
            ('start', 'celery', 1), ('restart', 'celery', 1), ('stop', 'celery', 0),
            ('status', 'celery', 0), ('restart', 'gunicorn', 0),
        ]:
            with (
                self.subTest(action=action, target=target),
                patch.object(supervisor.subprocess, 'run') as run,
                patch.object(supervisor.socket, 'socket') as socket,
            ):
                run.return_value.returncode = 0
                client = socket.return_value.__enter__.return_value
                client.makefile.return_value.__enter__.return_value.readline.return_value = 'OK\n'
                self.assertEqual(supervisor.request_control(action, target), 0)
                self.assertEqual(run.call_count, checks)
                client.sendall.assert_called_once_with(f'{action} {target}\n'.encode())


class SupervisorStopTests(TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.children = []
        for pid, name in enumerate(('celery_default', 'celery_ansible'), start=101):
            path = Path(directory, name + '.pid')
            path.write_text(str(pid))
            # The leaders have exited, but their descendants may still be running.
            self.children.append(({'name': name, 'pid_path': path}, SimpleNamespace(pid=pid, returncode=0)))
        self.manager = supervisor.Supervisor([])
        self.enterContext(patch.object(self.manager, 'reap'))
        self.killpg = self.enterContext(patch.object(supervisor.os, 'killpg'))
        self.clock = self.enterContext(patch.object(supervisor, 'time'))
        self.clock.monotonic.side_effect = [0, 0, 0, 1, 2]

    def test_exited_groups_skip_wait_and_force_kill(self) -> None:
        self.killpg.side_effect = ProcessLookupError
        self.manager.stop(self.children, in_place=True)
        self.clock.sleep.assert_not_called()
        self.assertFalse(any(sig == signal.SIGKILL for (pid, sig), _ in self.killpg.call_args_list))
        for service, _ in self.children:
            self.assertFalse(service['pid_path'].exists())

    def test_stop_waits_only_until_last_descendant_exits(self) -> None:
        probes = iter([False, True, False])

        def signal_group(pid: int, sig: int) -> None:
            if sig == 0 and not next(probes):
                raise ProcessLookupError

        self.killpg.side_effect = signal_group
        self.manager.stop(self.children, in_place=True)
        self.clock.sleep.assert_called_once_with(0.1)
        self.assertEqual(self.killpg.call_args_list, [
            call(101, signal.SIGTERM), call(102, signal.SIGTERM),
            call(101, 0), call(102, 0), call(102, 0),
        ])

    def test_timeout_targets_only_groups_not_confirmed_gone(self) -> None:
        def signal_group(pid: int, sig: int) -> None:
            if sig == 0:
                if pid == 101:
                    raise ProcessLookupError
                raise PermissionError

        self.killpg.side_effect = signal_group
        self.manager.stop(self.children)
        self.assertEqual(self.clock.sleep.call_count, 2)
        self.assertEqual(self.killpg.call_args_list[-1], call(102, signal.SIGKILL))
        self.assertNotIn(call(101, signal.SIGKILL), self.killpg.call_args_list)
