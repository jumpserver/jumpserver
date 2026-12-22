#!/usr/bin/env python3
"""Service supervision without importing Django."""

import ctypes
import datetime
import fcntl
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time


logger = logging.getLogger('jms.supervisor')


BASE_DIR = Path(__file__).resolve().parents[1]
CONTROL_PATH = BASE_DIR / 'tmp' / 'service-supervisor.sock'
GROUPS = {
    'celery': {'celery_default', 'celery_ansible', 'celery_combine', 'celery_notifications', 'beat'},
    'gunicorn': {'gunicorn'},
}
ACTIONS = {'start', 'stop', 'restart', 'status'}
WORKER_QUEUES = {
    'celery_default': 'celery',
    'celery_ansible': 'ansible',
    'celery_combine': 'ansible,celery',
    'celery_notifications': 'notifications',
}


def print_status(processes):
    print(f"{'SERVICE':<21} {'STATE':<10} {'PID':<8} HEARTBEAT")
    for name, pid, started, *node in processes:
        heartbeat = '-'
        if pid and name in WORKER_QUEUES:
            # Older supervisors only report the three fixed fields.
            worker = node[0] if node else WORKER_QUEUES[name]
            path = Path('/tmp') / f'worker_heartbeat_{worker}'
            try:
                updated = path.stat().st_mtime
            except OSError:
                updated = 0
            # Ignore a heartbeat left over from the previous worker.
            if updated < started:
                heartbeat = 'unavailable'
            else:
                age = max(0, int(time.time() - updated))
                heartbeat = f'{age}s ago' + (' (stale)' if age >= 20 else '')
        state = 'RUNNING' if pid else 'STOPPED'
        print(f"{name:<21} {state:<10} {pid or '-':<8} {heartbeat}")
    return 0 if all(row[1] for row in processes) else 3


def request_control(action, target):
    try:
        with open(__file__, 'rb') as lock, socket.socket(socket.AF_UNIX) as client:
            try:
                mode = fcntl.LOCK_SH if action == 'status' else fcntl.LOCK_EX
                fcntl.flock(lock, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.error('Another service operation is already in progress')
                return 1
            if target == 'celery' and action in ('start', 'restart'):
                # In-place service control bypasses jms. Check in a short-lived
                # process before asking the supervisor to stop any workers.
                check = subprocess.run([sys.executable, 'manage.py', 'check'], cwd=BASE_DIR / 'apps')
                if check.returncode:
                    return 1
            client.settimeout(130)
            client.connect(str(CONTROL_PATH))
            client.sendall(f'{action} {target}\n'.encode())
            with client.makefile('r') as reply:
                result = reply.readline().strip()
    except OSError as exc:
        logger.error('Cannot reach Core supervisor: %s', exc)
        return 1
    if action == 'status' and result.startswith('['):
        return print_status(json.loads(result))
    if result != 'OK':
        logger.error('%s %s failed: %s', action, target, result or 'supervisor disconnected')
        return 1
    logger.info('%s %s completed', action, target)
    return 0


class Supervisor:
    def __init__(self, services, stop_timeout=120):
        self.services = services
        self.stop_timeout = stop_timeout
        self.children = []
        self.stopping = False
        self.rotated_date = None

    def request_stop(self, signum, frame):
        self.stopping = True

    def become_subreaper(self):
        # Adopt and reap descendants if their immediate parent exits first.
        if sys.platform == 'linux':
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
                raise OSError(ctypes.get_errno(), 'Cannot become child subreaper')

    def start(self, services):
        # Only siblings can share the publisher. Never give its descriptor
        # to Gunicorn or the second (Ansible-only) worker.
        names = {s['name'] for s in services}
        worker = 'celery_combine' if 'celery_combine' in names else 'celery_default'
        default_settings = os.getenv('DJANGO_SETTINGS_MODULE', 'jumpserver.settings') == 'jumpserver.settings'
        if {'beat', worker} <= names and default_settings:
            scheduler, publisher = socket.socketpair()
            with scheduler, publisher:
                self._launch(services, {'beat': scheduler.fileno(), worker: publisher.fileno()})
        else:
            self._launch(services, {})

    def _launch(self, services, descriptors):
        for service in services:
            if self.stopping:
                break
            log_path = Path(service['log_path'])
            pid_path = Path(service['pid_path'])
            log_path.parent.mkdir(parents=True, exist_ok=True)
            pid_path.parent.mkdir(parents=True, exist_ok=True)
            # The launcher has already checked Django. Loading the URL tree
            # again would retain the Web API modules in every worker and Beat.
            env = None
            pass_fds = ()
            if service['name'] in GROUPS['celery']:
                env = dict(os.environ, CELERY_SKIP_CHECKS='1')
                env.pop('JMS_BEAT_PUBLISH_FD', None)
                if service['name'] in descriptors:
                    fd = descriptors[service['name']]
                    env['JMS_BEAT_PUBLISH_FD'] = str(fd)
                    pass_fds = (fd,)
            with log_path.open('ab', buffering=0) as output:
                service['started_at'] = time.time()
                process = subprocess.Popen(
                    service['cmd'], cwd=service['cwd'], stdout=output,
                    stderr=subprocess.STDOUT, start_new_session=True, env=env, pass_fds=pass_fds,
                )
            self.children.append((service, process))
            pid_path.write_text(str(process.pid))
            logger.info('Started %s pid=%s', service['name'], process.pid)

    def reap(self):
        managed = {process.pid: process for _, process in self.children}
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            if not pid:
                return
            if pid in managed:
                managed[pid].returncode = os.waitstatus_to_exitcode(status)

    def rotate_logs(self):
        now = datetime.datetime.now()
        if now.strftime('%H:%M') != '23:59' or self.rotated_date == now.date():
            return
        for service, _ in self.children:
            source = Path(service['log_path'])
            target = source.parent / now.strftime('%Y-%m-%d') / source.name
            if source.exists() and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                with source.open('r+b') as stream:
                    stream.truncate(0)
            expired = source.parent / (now - datetime.timedelta(days=7)).strftime('%Y-%m-%d')
            if expired.is_dir():
                shutil.rmtree(expired, ignore_errors=True)
        self.rotated_date = now.date()

    @staticmethod
    def signal_group(process, signum):
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            pass

    @staticmethod
    def _process_group_exists(pgid: int) -> bool:
        # Signal 0 probes the whole group, including children that outlive the leader.
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # The group exists, but we cannot signal it.
            return True
        return True

    def stop(self, children, *, in_place=False):
        # Stop scheduling first. Signal leaders so workers can finish in-flight tasks.
        children = sorted(children, key=lambda item: item[0]['name'] != 'beat')
        for service, process in children:
            if process.returncode is None:
                try:
                    os.kill(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + self.stop_timeout
        while any(p.returncode is None for _, p in children) and time.monotonic() < deadline:
            if in_place and self.stopping:
                return
            self.reap()
            time.sleep(0.1)
        # Give remaining descendants up to two seconds, tracking only live groups.
        pending = [process for _, process in children]
        for process in pending:
            self.signal_group(process, signal.SIGTERM)
        deadline = time.monotonic() + 2
        while pending and time.monotonic() < deadline:
            self.reap()
            pending = [p for p in pending if self._process_group_exists(p.pid)]
            if pending:
                time.sleep(0.1)
        for process in pending:
            self.signal_group(process, signal.SIGKILL)
        for service, process in children:
            if process.returncode is None:
                process.wait()
            path = Path(service['pid_path'])
            try:
                if path.read_text().strip() == str(process.pid):
                    path.unlink()
            except FileNotFoundError:
                pass
        self.reap()

    def control(self, action, target):
        names = GROUPS.get(target, set())
        # The original plan survives a stop, even when no children remain.
        services = [s for s in self.services if s['name'] in names]
        if action not in ACTIONS or not services:
            return 'Unknown action or service'
        if self.stopping:
            return 'Stopping Core'

        if action == 'status':
            self.reap()
            pids = {s['name']: p.pid for s, p in self.children if p.returncode is None}
            processes = []
            for service in services:
                name = service['name']
                row = [name, pids.get(name), service.get('started_at')]
                cmd = service.get('cmd', [])
                if name in WORKER_QUEUES and '-n' in cmd:
                    # Heartbeat files use the node prefix, including shared queues.
                    worker = cmd[cmd.index('-n') + 1].partition('@')[0]
                    if worker != WORKER_QUEUES[name]:
                        row.append(worker)
                processes.append(row)
            return json.dumps(processes)

        logger.info('Received %s %s', action, target)
        selected = [(s, p) for s, p in self.children if s['name'] in names]
        if selected and action in ('stop', 'restart'):
            self.stop(selected, in_place=True)
            if self.stopping:
                return 'Stopping Core'
            self.children = [(s, p) for s, p in self.children if s['name'] not in names]
        if action == 'restart' or (action == 'start' and not selected):
            self.start(services)
        return 'Stopping Core' if self.stopping else 'OK'

    def handle_control(self, listener):
        try:
            conn, _ = listener.accept()
        except (socket.timeout, ConnectionAbortedError):
            return
        with conn:
            conn.settimeout(1)
            try:
                with conn.makefile('rb') as request:
                    command = request.readline(32).strip().decode('ascii')
            except (OSError, UnicodeError):
                return
            action, _, target = command.partition(' ')
            result = self.control(action, target)
            try:
                conn.sendall((result + '\n').encode())
            except OSError:
                # A disconnected CLI must not bring down the supervised processes.
                pass

    def run(self):
        self.become_subreaper()
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
            signal.signal(signum, self.request_stop)
        exit_code = 0
        listener = None
        try:
            # Only the merged Core owns the control socket. Standalone web and
            # task supervisors may share the same runtime directory.
            names = {service['name'] for service in self.services}
            if 'gunicorn' in names and not names.isdisjoint(GROUPS['celery']):
                listener = socket.socket(socket.AF_UNIX)
                CONTROL_PATH.parent.mkdir(parents=True, exist_ok=True)
                CONTROL_PATH.unlink(missing_ok=True)
                listener.bind(str(CONTROL_PATH))
                CONTROL_PATH.chmod(0o600)
                listener.listen(1)
                listener.settimeout(0.2)
            self.start(self.services)
            while not self.stopping:
                self.reap()
                exited = [(s, p) for s, p in self.children if p.returncode is not None]
                if exited:
                    for service, process in exited:
                        logger.error('%s exited with status %s', service['name'], process.returncode)
                    exit_code = 1
                    break
                try:
                    self.rotate_logs()
                except OSError:
                    logger.exception('Log rotation failed; services remain running')
                if listener is None:
                    time.sleep(0.2)
                else:
                    self.handle_control(listener)
        except Exception:
            logger.exception('Service supervision failed')
            exit_code = 1
        finally:
            if listener is not None:
                listener.close()
            self.stop(self.children)
            if listener is not None:
                CONTROL_PATH.unlink(missing_ok=True)
        return exit_code


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if len(sys.argv) == 3 and sys.argv[1].startswith('--') and sys.argv[1][2:] in ACTIONS:
        return request_control(sys.argv[1][2:], sys.argv[2])
    path = Path(sys.argv[1])
    try:
        plan = json.loads(path.read_text())
    finally:
        path.unlink()
    if not plan['services']:
        raise ValueError('No services to supervise')
    supervisor = Supervisor(plan['services'])
    daemon_plan = plan.get('daemon')
    if not daemon_plan:
        return supervisor.run()

    import daemon
    from daemon.pidfile import TimeoutPIDLockFile

    pid_path = Path(daemon_plan['pid_path'])
    log_path = Path(daemon_plan['log_path'])
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    pid_lock = TimeoutPIDLockFile(str(pid_path), acquire_timeout=0)
    if pid_lock.is_locked():
        pid = pid_lock.read_pid()
        if pid and pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise RuntimeError(f'JumpServer daemon is already running: {pid}')
        pid_lock.break_lock()
    with log_path.open('a') as output:
        with daemon.DaemonContext(
            pidfile=pid_lock, stdout=output, stderr=output,
            signal_map={
                signum: supervisor.request_stop
                for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)
            },
            detach_process=True,
        ):
            return supervisor.run()


if __name__ == '__main__':
    sys.exit(main())
