"""Webhook event catalog and the event envelope.

Every webhook request describes one event in a stable envelope::

    {
        "id": "<uuid>", "type": "command.rejected", "version": "1",
        "occurred_at": "2026-01-01T00:00:00+00:00",
        "org": {"id": "...", "name": "..."},   # null for system events
        "actor": {"type": "user", "id": "...", "username": "...", "name": "..."},
        "resource": {"type": "session", "id": "...", "name": "..."},
        "source": {"ip": "...", "component": "..."},
        "data": {...},
        "detail_url": "https://jumpserver.example/ui/#/audit/..."
    }

Receivers must deduplicate by ``id``; delivery is at least once and unordered.
"""
import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.utils import timezone
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _

ENVELOPE_VERSION = '1'
ENVELOPE_ROOTS = frozenset({
    'id', 'type', 'type_label', 'version', 'occurred_at', 'org', 'actor',
    'resource', 'source', 'data', 'detail_url',
})


# Envelopes are stored as JSON and read back from the database, so they are
# plain dictionaries with the shape documented above.
EnvelopeParty = dict[str, str]
EventEnvelope = dict[str, Any]


@dataclass(frozen=True)
class WebhookEventType:
    code: str
    label: Promise
    category: str
    category_label: Promise
    # Keys of ``data`` that may hold command text, file names or similar
    # content. They are removed unless the webhook includes details.
    detail_fields: tuple[str, ...] = ()
    # ``data`` keys shown in bot messages, with their display labels.
    summary_fields: tuple[tuple[str, Promise], ...] = ()
    sample_data: dict[str, Any] = field(default_factory=dict)


_registry: dict[str, WebhookEventType] = {}


def register_event_type(event_type: WebhookEventType) -> WebhookEventType:
    if event_type.code in _registry:
        raise ValueError(f'Duplicate webhook event type: {event_type.code}')
    _registry[event_type.code] = event_type
    return event_type


def get_event_type(code: str) -> WebhookEventType | None:
    return _registry.get(code)


def get_event_types() -> list[WebhookEventType]:
    return list(_registry.values())


PING = register_event_type(WebhookEventType(
    code='webhook.ping',
    label=_('Webhook test'),
    category='webhook',
    category_label=_('Webhook'),
    summary_fields=(('message', _('Message')),),
    sample_data={'message': 'This is a test event from JumpServer.'},
))


def build_envelope(
        event_type: WebhookEventType, *, org_id: str | None = None, org_name: str = '',
        actor: EnvelopeParty | None = None, resource: EnvelopeParty | None = None,
        source: dict[str, str] | None = None, data: dict[str, Any] | None = None,
        detail_url: str = '', occurred_at: datetime | None = None, event_id: str | None = None,
) -> EventEnvelope:
    occurred_at = occurred_at or timezone.now()
    return {
        'id': event_id or str(uuid.uuid4()),
        'type': event_type.code,
        'version': ENVELOPE_VERSION,
        'occurred_at': occurred_at.isoformat(),
        'org': {'id': str(org_id), 'name': org_name} if org_id else None,
        'actor': actor,
        'resource': resource,
        'source': source,
        'data': data or {},
        'detail_url': detail_url,
    }


def build_ping_envelope(actor: EnvelopeParty | None = None) -> EventEnvelope:
    return build_envelope(
        PING, actor=actor,
        data=copy.deepcopy(PING.sample_data),
    )


def redact_envelope(envelope: EventEnvelope, include_details: bool) -> EventEnvelope:
    envelope = copy.deepcopy(envelope)
    event_type = get_event_type(envelope['type'])
    if include_details or not event_type:
        return envelope
    for key in event_type.detail_fields:
        envelope['data'].pop(key, None)
    return envelope
