from tempfile import TemporaryDirectory

from libs.process.ssh import kill_ansible_ssh_process
from ops.ansible.cleaner import cleanup_post_run
from ops.ansible.runners.base import BaseRunner

__all__ = ['AnsibleNativeRunner']


class AnsibleNativeRunner(BaseRunner):
    @classmethod
    def kill_precess(cls, pid):
        return kill_ansible_ssh_process(pid)

    @cleanup_post_run
    def run(self) -> None:
        import ansible_runner

        # Keep connection reuse within a run. A concurrent job or a later
        # credential rotation must not inherit this job's authenticated SSH session.
        with TemporaryDirectory(prefix='jms-ssh-') as directory:
            self.runner_params['envvars'] = {
                **(self.runner_params.get('envvars') or {}),
                'ANSIBLE_SSH_CONTROL_PATH_DIR': directory,
            }
            ansible_runner.run(
                event_handler=self.get_event_handler(),
                status_handler=self.get_status_handler(),
                **self.runner_params,
            )
