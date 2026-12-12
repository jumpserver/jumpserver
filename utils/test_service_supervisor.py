import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from utils import service_supervisor as supervisor


class SupervisorCheckTests(TestCase):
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
