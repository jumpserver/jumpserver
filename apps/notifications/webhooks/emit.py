"""Publish business events to matching webhooks.

Call :func:`emit_event` where a fact becomes true, inside the business
transaction when there is one. Deliveries are saved with that transaction and
sent after it commits, so a rolled back change sends nothing. Emitting never
raises: a webhook problem must not break the operation that produced the event.
"""
import json
import uuid
from datetime import datetime
from typing import Any

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction

from common.utils import get_logger
from notifications import webhooks
from .events import EnvelopeParty, WebhookEventType, build_envelope

logger = get_logger(__name__)

# Event ids derived from a dedupe key stay the same when a trigger fires twice
# for one fact, so each webhook receives the event once.
EVENT_ID_NAMESPACE = uuid.UUID('5d3f4c1e-8a4b-4f0e-9a43-6b1c2d7e9f10')


def user_party(user: Any) -> EnvelopeParty | None:
    """Describe a user. Accepts a user object or a username string."""
    if not user:
        return None
    if isinstance(user, str):
        return {'type': 'user', 'id': '', 'username': user, 'name': user}
    return {
        'type': 'user', 'id': str(user.id),
        'username': str(getattr(user, 'username', '') or ''),
        'name': str(getattr(user, 'name', '') or ''),
    }


def system_party(name: str = 'JumpServer') -> EnvelopeParty:
    return {'type': 'system', 'id': '', 'username': '', 'name': name}


def resource_party(resource_type: str, obj: Any = None, *, id: Any = '', name: Any = '') -> EnvelopeParty:
    if obj is not None:
        id = id or getattr(obj, 'id', '')
        name = name or str(obj)
    return {'type': resource_type, 'id': str(id or ''), 'name': str(name or '')}


def ui_url(path: str, org_id: Any = None) -> str:
    """An absolute link to a Lina page, such as ``/audit/audits/sessions/<id>``."""
    site_url = (settings.SITE_URL or '').rstrip('/')
    if not site_url or not path:
        return ''
    url = f'{site_url}/ui/#{path}'
    if org_id:
        url += ('&' if '?' in url else '?') + f'oid={org_id}'
    return url


def _org_scope(org_id: Any) -> tuple[str | None, str]:
    from orgs.models import Organization

    if not org_id:
        return None, ''
    org_id = str(org_id)
    # Objects in the root and system organizations are not tied to one organization.
    if org_id in (Organization.ROOT_ID, Organization.SYSTEM_ID):
        return None, ''
    org = Organization.get_instance(org_id)
    return org_id, str(org.name) if org else ''


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder, ensure_ascii=False))


def emit_event(
        event_type: WebhookEventType, *, org_id: Any = None, actor: EnvelopeParty | None = None,
        resource: EnvelopeParty | None = None, source: dict[str, str] | None = None,
        data: dict[str, Any] | None = None, detail_url: str = '',
        occurred_at: datetime | None = None, dedupe_key: str = '',
) -> int:
    """Queue the event for every matching webhook. Returns the number queued."""
    if not webhooks.is_enabled():
        return 0
    return _emit(
        event_type, org_id=org_id, actor=actor, resource=resource, source=source,
        data=data, detail_url=detail_url, occurred_at=occurred_at, dedupe_key=dedupe_key,
    )


def _emit(
        event_type: WebhookEventType, *, org_id: Any = None, actor: EnvelopeParty | None = None,
        resource: EnvelopeParty | None = None, source: dict[str, str] | None = None,
        data: dict[str, Any] | None = None, detail_url: str = '',
        occurred_at: datetime | None = None, dedupe_key: str = '',
) -> int:
    """Triggers already checked the license before collecting any event data."""
    try:
        from .delivery import enqueue_delivery, matching_webhooks

        # Even the subscription lookup can abort a PostgreSQL transaction.
        # Roll back to the savepoint before catching a webhook failure so the
        # business change can still commit and successful deliveries follow it.
        with transaction.atomic():
            targets = matching_webhooks(event_type.code)
            if not targets:
                return 0
            org_id, org_name = _org_scope(org_id)
            event_id = None
            if dedupe_key:
                event_id = str(uuid.uuid5(EVENT_ID_NAMESPACE, f'{event_type.code}:{dedupe_key}'))
            envelope = build_envelope(
                event_type, org_id=org_id, org_name=org_name, actor=actor, resource=resource,
                source={k: str(v) for k, v in (source or {}).items() if v} or None,
                data=_json_safe(data or {}), detail_url=detail_url,
                occurred_at=occurred_at, event_id=event_id,
            )
            return sum(1 for webhook in targets if enqueue_delivery(webhook, envelope))
    except Exception:
        logger.exception('Unable to emit webhook event %s.', event_type.code)
        return 0
