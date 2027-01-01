import json
import logging
import os
import queue
import threading
import time
from collections import defaultdict
from typing import Any, TYPE_CHECKING
from functools import reduce
from uuid import UUID

from django.conf import settings

from .host_events import HostEventRecorder, collect_host_stats
from .utils import get_ansible_task_log_path

if TYPE_CHECKING:
    from ops.parameters import SecretMasker


class DefaultCallback:
    STATUS_MAPPER = {
        "successful": "success",
        "failure": "failed",
        "failed": "failed",
        "running": "running",
        "pending": "pending",
        "timeout": "timeout",
        "canceled": "canceled",
        "unknown": "unknown",
    }

    def __init__(self):
        self.result = dict(
            ok=defaultdict(dict),
            failures=defaultdict(dict),
            dark=defaultdict(dict),
            skipped=defaultdict(dict),
            ignored=defaultdict(dict),
        )
        self.summary = dict(
            ok=[],
            failures={},
            dark={},
            skipped=[],
        )
        self.status = "running"
        self.finished = False
        self.local_pid = 0
        self.private_data_dir = None
        # Hosts disappear from this mapping only after Ansible emits a
        # terminal event for the current task. This makes slow or blocked
        # connections observable while ansible-runner is still waiting.
        self.running_hosts = {}
        # Per-host task outcomes and timing, kept bounded, for per-host results.
        self.host_events = HostEventRecorder()
        # Per-host counts from playbook_on_stats: ok, changed, failures, dark, ...
        self.host_stats = {}

    @property
    def host_results(self):
        results = defaultdict(dict)
        for state, hosts in self.result.items():
            for host, items in hosts.items():
                results[host][state] = items
        return results

    def is_success(self):
        return self.status == "success"

    @staticmethod
    def format_task_output(data):
        output = data.get('stdout')
        if data.get('event') != 'runner_on_ok':
            return output
        event_data = data.get('event_data') or {}
        result = event_data.get('res') or {}
        if result.get('_ansible_no_log'):
            return output
        probe = (
            (result.get('ansible_facts') or {}).get('jms_credential_probe')
            or result
        )
        if probe.get('auth_status') != 'unknown' or probe.get('_ansible_no_log'):
            return output

        # An inconclusive probe exits normally so that account automation can
        # distinguish it from rejected credentials. Do not display it as a
        # successful verification or change the underlying Ansible result.
        host = event_data.get('host') or event_data.get('remote_addr') or ''
        delegated = (result.get('_ansible_delegated_vars') or {}).get('ansible_host')
        if delegated:
            host = f'{host} -> {delegated}'
        reason_code = probe.get('reason_code') or 'PROBE_ERROR'
        verification_error = reason_code in {
            'SSH_TIMEOUT', 'CONNECTION_FAILED', 'SSH_PROTOCOL_ERROR',
            'NETWORK_OR_GATEWAY_ERROR', 'PROBE_ERROR',
        }
        # A failed probe is an error at this step, even though it leaves the
        # remote credential's validity unknown at the account level.
        color = '31' if verification_error else '33'
        label = 'verification error' if verification_error else 'verification pending'
        detail = {'reason_code': reason_code}
        if probe.get('msg'):
            detail['msg'] = probe['msg']
        # Only log diagnostic fields; result/invocation may contain credentials.
        detail = json.dumps(detail, ensure_ascii=False)
        host = json.dumps(str(host), ensure_ascii=False)[1:-1]
        return f'\033[0;{color}m{label}: [{host}] => {detail}\033[0m'

    def event_handler(self, data: dict, **kwargs: Any) -> None:
        event = data.get("event", None)
        if not event:
            return

        stages = self.host_events.stages
        if stages and event in ('playbook_on_play_start', 'playbook_on_stats'):
            stages.boundary(data)
            self.summary.update(stages.summary)

        pid = data.get("pid", None)
        if pid:
            self.write_pid(pid)

        event_data = data.get("event_data", {})
        # runner_on_start carries `host` but no `remote_addr`; terminal host
        # events normally carry both. Prefer the displayed remote name while
        # retaining the start event needed for in-flight host tracking.
        host = (
            event_data.get("remote_addr")
            or event_data.get("host")
            or ""
        )
        task = event_data.get("task", "")
        res = event_data.get("res", {})
        handler = getattr(self, event, self.on_any)
        handler(event_data, host=host, task=task, res=res)

    def runner_on_ok(self, event_data, host=None, task=None, res=None):
        self._finish_host_task(host, task)
        res = res or {}
        self.host_events.record(host, 'ok', event_data, res)
        detail = {
            "action": event_data.get("task_action", ""),
            "res": res,
            "rc": res.get("rc", 0),
            "stdout": res.get("stdout", ""),
        }
        self.result["ok"][host][task] = detail

    def runner_on_skipped(self, event_data, host=None, task=None, **kwargs):
        self._finish_host_task(host, task)
        self.host_events.record(host, 'skipped', event_data, {})
        detail = {
            "action": event_data.get("task_action", ""),
            "res": {},
            "rc": 0,
        }
        self.result["skipped"][host][task] = detail

    def runner_on_failed(self, event_data, host=None, task=None, res=None, **kwargs):
        self._finish_host_task(host, task)
        res = res or {}
        detail = {
            "action": event_data.get("task_action", ""),
            "res": res,
            "rc": res.get("rc", 0),
            "stdout": res.get("stdout", ""),
            "stderr": ";".join([res.get("stderr", ""), res.get("msg", "")]).strip(";"),
        }
        ignore_errors = event_data.get("ignore_errors", False)
        self.host_events.record(host, 'ignored' if ignore_errors else 'failed', event_data, res)
        error_key = "ignored" if ignore_errors else "failures"
        self.result[error_key][host][task] = detail

    def runner_on_unreachable(
            self, event_data, host=None, task=None, res=None, **kwargs
    ):
        self._finish_host_task(host, task)
        res = res or {}
        detail = {
            "action": event_data.get("task_action", ""),
            "res": res,
            "rc": 255,
            "stderr": ";".join([res.get("stderr", ""), res.get("msg", "")]).strip(";"),
        }
        ignore_unreachable = event_data.get("ignore_unreachable", False)
        if not ignore_unreachable:
            ignore_unreachable = self._task_path_ignores_unreachable(
                event_data.get("task_path", "")
            )
        self.host_events.record(
            host, 'ignored' if ignore_unreachable else 'unreachable', event_data, res
        )
        error_key = "ignored" if ignore_unreachable else "dark"
        self.result[error_key][host][task] = detail

    @staticmethod
    def _task_path_ignores_unreachable(task_path):
        if not task_path or ":" not in task_path:
            return False

        path, line_str = task_path.rsplit(":", 1)
        try:
            line_no = int(line_str)
        except ValueError:
            return False

        try:
            with open(path, "r") as f:
                lines = f.readlines()
        except OSError:
            return False

        line_no = max(1, min(line_no, len(lines)))

        def is_task_start(line):
            stripped = line.lstrip(" \t")
            return stripped.startswith("- ")

        start_idx = None
        start_indent = 0
        for idx in range(line_no - 1, -1, -1):
            if is_task_start(lines[idx]):
                start_idx = idx
                start_indent = len(lines[idx]) - len(lines[idx].lstrip(" \t"))
                break

        if start_idx is None:
            return False

        for line in lines[start_idx + 1:]:
            stripped = line.lstrip(" \t")
            if stripped.startswith("- "):
                curr_indent = len(line) - len(stripped)
                if curr_indent <= start_indent:
                    break
            if "ignore_unreachable:" in line:
                return True

        return False

    def runner_on_start(
            self, event_data, host=None, task=None, **kwargs
    ):
        if not host:
            return
        self.host_events.started(host, event_data)
        self.running_hosts[host] = {
            'task': task or '',
            'started_at': time.monotonic(),
        }

    def _finish_host_task(self, host, task):
        if not host:
            return
        current = self.running_hosts.get(host)
        if not current:
            return
        if task and current.get('task') and current['task'] != task:
            return
        self.running_hosts.pop(host, None)

    def get_running_hosts(self):
        now = time.monotonic()
        return {
            host: {
                'task': detail.get('task', ''),
                'elapsed': max(
                    0, int(now - detail.get('started_at', now))
                ),
            }
            for host, detail in self.running_hosts.items()
        }

    def runner_retry(self, event_data, **kwargs):
        pass

    def runner_on_file_diff(self, event_data, **kwargs):
        pass

    def runner_item_on_failed(self, event_data, **kwargs):
        pass

    def runner_item_on_skipped(self, event_data, **kwargs):
        pass

    def playbook_on_play_start(self, event_data, **kwargs):
        pass

    def playbook_on_stats(self, event_data, **kwargs):
        self.finished = True
        self.running_hosts.clear()
        self.host_stats = collect_host_stats(event_data)
        error_func = (
            lambda err, task_detail: err
                                     + f"{task_detail[0]}: {task_detail[1]['stderr']};"
        )
        for tp in ["dark", "failures"]:
            for host, tasks in self.result[tp].items():
                error = reduce(error_func, tasks.items(), "").strip(";")
                self.summary[tp][host] = error
        failures = list(self.result["failures"].keys())
        dark_or_failures = list(self.result["dark"].keys()) + failures

        for host, tasks in self.result.get("ignored", {}).items():
            ignore_errors = reduce(error_func, tasks.items(), "").strip(";")
            if host in failures:
                self.summary["failures"][host] += ignore_errors

        self.summary["ok"] = list(set(self.result["ok"].keys()) - set(dark_or_failures))
        self.summary["skipped"] = list(
            set(self.result["skipped"].keys()) - set(dark_or_failures)
        )

    def playbook_on_include(self, event_data, **kwargs):
        pass

    def playbook_on_notify(self, event_data, **kwargs):
        pass

    def playbook_on_vars_prompt(self, event_data, **kwargs):
        pass

    def playbook_on_handler_task_start(self, event_data, **kwargs):
        pass

    def playbook_on_no_hosts_matched(self, event_data, **kwargs):
        pass

    def playbook_on_no_hosts_remaining(self, event_data, **kwargs):
        pass

    def playbook_on_start(self, event_data, **kwargs):
        inventory_path = os.path.join(self.private_data_dir, 'inventory', 'hosts')
        if os.path.exists(inventory_path):
            os.remove(inventory_path)

    def warning(self, event_data, **kwargs):
        pass

    def on_any(self, event_data, **kwargs):
        pass

    def status_handler(self, data, **kwargs):
        status = data.get("status", "")
        self.status = self.STATUS_MAPPER.get(status, "unknown")
        self.private_data_dir = (
            data.get("private_data_dir") or self.private_data_dir
        )

    def write_pid(self, pid):
        if not self.private_data_dir:
            return
        pid_filepath = os.path.join(self.private_data_dir, "local.pid")
        with open(pid_filepath, "w") as f:
            f.write(str(pid))


class TaskLogCallback(DefaultCallback):
    """Keep task log I/O off the thread consuming ansible-runner events."""

    _LOG_QUEUE_SIZE = 4096
    _LOG_BATCH_SIZE = 64

    def __init__(self, task_id: str | UUID | None = None) -> None:
        super().__init__()
        self.task_id = task_id
        self.masker: SecretMasker | None = None
        self._log_queue: queue.Queue[str] = queue.Queue(maxsize=self._LOG_QUEUE_SIZE)
        self._log_thread: threading.Thread | None = None
        self._last_pid: tuple[str, int] | None = None

    def write_pid(self, pid: int) -> None:
        if not self.private_data_dir:
            return
        key = (self.private_data_dir, pid)
        if key == self._last_pid:
            return
        # Keep the legacy stop signal available without polling the shared filesystem.
        super().write_pid(pid)
        self._last_pid = key

    def write_task_output(self, output: object) -> None:
        if not self.task_id or not output:
            return
        line = self.masker.text(str(output)) if self.masker else str(output)
        if not line.endswith(('\n', '\r')):
            line += '\n'
        if self._log_thread is None:
            writer = threading.Thread(target=self._write_task_log, name='ansible-task-log', daemon=True)
            writer.start()
            self._log_thread = writer
        try:
            self._log_queue.put(line)
        except queue.ShutDown:
            # The writer reports its own errors. Keep processing host results.
            return

    def _next_log_batch(self) -> str:
        # Wait only for the first entry so live logs never wait for a full batch.
        lines = [self._log_queue.get()]
        while len(lines) < self._LOG_BATCH_SIZE:
            try:
                lines.append(self._log_queue.get_nowait())
            except (queue.Empty, queue.ShutDown):
                break
        return ''.join(lines)

    def _write_task_log(self) -> None:
        try:
            path = get_ansible_task_log_path(self.task_id)
            with open(path, 'a', encoding='utf-8') as log:
                while True:
                    log.write(self._next_log_batch())
                    log.flush()
        except queue.ShutDown:
            return
        except Exception:
            # Release producers blocked on a full queue if opening or writing fails.
            self._log_queue.shutdown(immediate=True)
            logging.getLogger(__name__).exception('Failed to write Ansible task log for %s', self.task_id)

    def event_handler(self, data, **kwargs):
        self.write_task_output(self.format_task_output(data))
        return super().event_handler(data, **kwargs)

    def close(self) -> None:
        # Normal shutdown drains pending output before the Celery end marker is appended.
        self._log_queue.shutdown()
        if self._log_thread is not None:
            self._log_thread.join()
