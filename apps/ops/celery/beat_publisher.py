"""Publish scheduled tasks on a dedicated thread, outside both task pools."""
import logging
import socket
from typing import Any

from celery import Celery
from django.conf import settings
from django.core.cache import cache
from django.utils.translation import override
from kombu.utils.json import loads

from common.db.utils import safe_db_connection
from orgs.utils import tmp_to_root_org

logger = logging.getLogger(__name__)


def publish(app: Celery, owner: str, name: str, args: list, kwargs: dict, options: dict[str, Any]) -> None:
    # Check again on this side of the pipe in case the scheduler lost its
    # lease while the message was in transit.
    lock_factory = getattr(cache, 'lock', None)
    if lock_factory is None:
        raise RuntimeError('Beat publishing requires a cache supporting distributed locks')
    lock = lock_factory('beat-distribute-start-lock', expire=60, auto_renewal=False)
    if not owner or lock.get_owner_id() != owner:
        raise RuntimeError('Refusing to publish for a former Beat leader')
    with tmp_to_root_org(), override(settings.LANGUAGE_CODE):
        task = app.tasks.get(name)
        if task is None:
            app.send_task(name, args, kwargs, **options)
        else:
            task.apply_async(tuple(args), kwargs, **options)


def serve(channel: socket.socket, app: Celery) -> None:
    # A single supervisor-owned socket pair, one request in flight at a time.
    # The worker never listens on a filesystem path or on the network.
    with channel, channel.makefile('rb') as requests:
        app.set_current()
        channel.sendall(b'R')
        for request in requests:
            try:
                with safe_db_connection():
                    publish(app, *loads(request))
            except Exception:
                logger.exception('Failed to publish a scheduled task')
                reply = b'0'
            else:
                reply = b'1'
            try:
                channel.sendall(reply)
            except BrokenPipeError:
                return
