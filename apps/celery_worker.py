"""Worker-only entry point for the JumpServer service supervisor."""

import os


def main() -> None:
    # The supervisor already ran Django's system checks. Keep this local to workers.
    os.environ['CELERY_SKIP_CHECKS'] = 'true'
    from celery import maybe_patch_concurrency

    maybe_patch_concurrency()

    # Import only the worker command, avoiding the AMQP REPL and unrelated CLI plugins.
    from celery.bin.base import CLIContext
    from celery.bin.worker import worker
    from ops.celery import app

    context = CLIContext(app=app, no_color=bool(os.environ.get('NO_COLOR')), workdir=None)
    worker.main(obj=context, auto_envvar_prefix='CELERY_WORKER')


if __name__ == '__main__':
    main()
