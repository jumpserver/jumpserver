"""Short-lived advisory presence for tabs editing a job draft."""
import logging
from time import time
from uuid import UUID

from django.core.cache import cache
from django.utils.encoding import force_str
from rest_framework import serializers

from common.utils.connection import get_redis_client
from ops.models import JobTemplate
from users.models import User

logger = logging.getLogger(__name__)
PRESENCE_TTL = 90


class JobEditPresenceSerializer(serializers.Serializer):
    session_id = serializers.UUIDField()
    leaving = serializers.BooleanField(default=False)


class JobEditorSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class JobEditPresenceResultSerializer(serializers.Serializer):
    editors = JobEditorSerializer(many=True)


def update_edit_presence(job: JobTemplate, user: User, session_id: UUID, leaving: bool = False) -> list[dict[str, str]]:
    key = cache.make_key(f'ops:job-editors:{job.org_id}:{job.workspace_id}:{job.pk}')
    member = f'{user.pk}:{session_id}'
    now = time()
    try:
        # A single Redis transaction prunes stale tabs, updates this tab and reads all peers.
        with get_redis_client().pipeline() as pipe:
            pipe.zremrangebyscore(key, '-inf', now - PRESENCE_TTL)
            if leaving:
                pipe.zrem(key, member)
            else:
                pipe.zadd(key, {member: now})
                pipe.expire(key, PRESENCE_TTL)
            pipe.zrange(key, 0, -1)
            members = pipe.execute()[-1]
    except Exception:
        # Saving a draft never depends on this optional hint.
        logger.warning('Job edit presence unavailable', exc_info=True)
        return []

    # Exclude only this tab, so a second tab of the same user still triggers a warning.
    ids = {item.partition(':')[0] for item in map(force_str, members) if item != member}
    editors = User.objects.filter(pk__in=ids).order_by('name', 'pk').values_list('pk', 'name')
    return [{'id': str(pk), 'name': name} for pk, name in editors]
