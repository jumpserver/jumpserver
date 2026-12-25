"""Celery worker entry point for services launched by the Core supervisor."""

import os
import sys


def main() -> None:
    # This supervisor flag belongs to our launcher, not the Celery CLI.
    embed_beat = '--jms-embed-beat' in sys.argv
    if embed_beat:
        sys.argv.remove('--jms-embed-beat')

    from celery import maybe_patch_concurrency

    # Resolve the selected pool before importing Django or worker internals.
    maybe_patch_concurrency()

    # Preserve the environment aliases normally handled by Celery's top-level command.
    for name in ('BROKER_URL', 'RESULT_BACKEND', 'LOADER', 'CONFIG_MODULE'):
        if value := os.environ.get(name):
            os.environ[f'CELERY_{name}'] = value

    # Avoid importing the multi-command CLI, including its interactive AMQP shell.
    from celery import concurrency
    from celery.bin.base import CLIContext
    from celery.bin.worker import worker
    from ops.celery import app

    # Fetch the next task as soon as a thread frees up; see ops.celery.thread_pool.
    # The Celery stubs omit the pool alias table.
    concurrency.ALIASES['threads'] = 'ops.celery.thread_pool:TaskPool'  # pyright: ignore[reportAttributeAccessIssue]

    if embed_beat:
        from ops.celery.beat_leader import install_embedded_beat

        install_embedded_beat(app)

    context = CLIContext(app=app, no_color=bool(os.environ.get('NO_COLOR')), workdir=None)
    worker.main(obj=context, auto_envvar_prefix='CELERY_WORKER')


if __name__ == '__main__':
    main()
