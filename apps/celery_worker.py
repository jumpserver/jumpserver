"""Worker-only entry point for the JumpServer service supervisor."""

import os
import sys

EMBED_BEAT_FLAG = '--jms-embed-beat'


def main() -> None:
    # Our own flag; Celery's worker command must not see it.
    embed_beat = EMBED_BEAT_FLAG in sys.argv
    if embed_beat:
        sys.argv = [arg for arg in sys.argv if arg != EMBED_BEAT_FLAG]
    # The supervisor already ran Django's system checks. Keep this local to workers.
    os.environ['CELERY_SKIP_CHECKS'] = 'true'
    from celery import maybe_patch_concurrency

    maybe_patch_concurrency()

    # Import only the worker command, avoiding the AMQP REPL and unrelated CLI plugins.
    from celery.bin.base import CLIContext
    from celery.bin.worker import worker
    from ops.celery import app

    if embed_beat:
        from ops.celery.beat_leader import install_embedded_beat

        install_embedded_beat(app)

    context = CLIContext(app=app, no_color=bool(os.environ.get('NO_COLOR')), workdir=None)
    worker.main(obj=context, auto_envvar_prefix='CELERY_WORKER')


if __name__ == '__main__':
    main()
