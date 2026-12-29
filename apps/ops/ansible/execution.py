from pathlib import Path

from django.conf import settings


def get_ansible_execution_backend():
    return 'ssh' if settings.ANSIBLE_DOCKER_ENABLED else 'native'


def use_ansible_ssh_executor():
    return get_ansible_execution_backend() == 'ssh'


def is_ansible_executor_configured() -> bool:
    if not use_ansible_ssh_executor():
        return True
    paths = (settings.ANSIBLE_EXECUTOR_PRIVATE_KEY, settings.ANSIBLE_EXECUTOR_KNOWN_HOSTS)
    return bool(settings.ANSIBLE_EXECUTOR_HOST) and all(path and Path(path).is_file() for path in paths)
