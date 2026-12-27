import os
import socket
from typing import Any

from libs.process.ssh import kill_ansible_ssh_process
from ops.ansible.cleaner import cleanup_post_run
from ops.ansible.runners.base import BaseRunner

__all__ = ['AnsibleNativeRunner']


class AnsibleNativeRunner(BaseRunner):
    @classmethod
    def kill_precess(cls, pid: int | dict[str, Any]) -> None:
        if isinstance(pid, dict):
            if pid.get('backend') not in (None, 'native'):
                return
            host = pid.get('host')
            if host and host != socket.gethostname():
                return
            worker_pid = pid.get('worker_pid')
            if worker_pid is not None and worker_pid != os.getpid():
                return
            target_pid = pid.get('pid')
            if isinstance(target_pid, bool) or not isinstance(target_pid, int) or target_pid <= 0:
                return
            return kill_ansible_ssh_process(target_pid)
        return kill_ansible_ssh_process(pid)

    @cleanup_post_run
    def run(self) -> None:
        import ansible_runner

        ansible_runner.run(
            event_handler=self.get_event_handler(),
            status_handler=self.get_status_handler(),
            **self.runner_params,
        )
