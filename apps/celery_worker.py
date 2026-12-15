"""Celery worker entry point for services launched by the Core supervisor."""

import os


def main() -> None:
    from celery import maybe_patch_concurrency

    # Resolve the selected pool before importing Django or worker internals.
    maybe_patch_concurrency()

    # Preserve the environment aliases normally handled by Celery's top-level command.
    for name in ('BROKER_URL', 'RESULT_BACKEND', 'LOADER', 'CONFIG_MODULE'):
        if value := os.environ.get(name):
            os.environ[f'CELERY_{name}'] = value

    # Avoid importing the multi-command CLI, including its interactive AMQP shell.
    from celery.bin.base import CLIContext
    from celery.bin.worker import worker
    from ops.celery import app

    context = CLIContext(app=app, no_color=bool(os.environ.get('NO_COLOR')), workdir=None)
    worker.main(obj=context, auto_envvar_prefix='CELERY_WORKER')


if __name__ == '__main__':
    main()
