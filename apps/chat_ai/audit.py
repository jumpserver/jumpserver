"""Versioned audit projection supplied by Kael in a signed runtime commit."""
import re
from datetime import timedelta
from typing import Any, TypedDict

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from chat_ai.models import AuditConversation, AuditMessage
from common.utils import get_log_keep_day
from orgs.utils import tmp_to_root_org
from terminal.const import SessionType
from terminal.models import Session


SECRET_PATTERNS = [
    re.compile(r'-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----', re.I | re.S),
    re.compile(r'\bBearer\s+[A-Za-z0-9._~+/=-]+', re.I),
    re.compile(r'\bsk-[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'\bAKIA[A-Z0-9]{16}\b'),
    re.compile(r'\b(password|passphrase|secret|token|api[ _-]?key|authorization|cookie)\b\s*(?:is|[:=])\s*[^\s,;]+', re.I),
    re.compile(r'(密码|口令|密钥|令牌|私钥)\s*(?:是|为|[:：=])\s*[^\s,，；;]+'),
]


def sanitize_audit_text(value):
    for pattern in SECRET_PATTERNS:
        value = pattern.sub('[REDACTED]', value)
    return value[:32768].strip()


class AuditProjection(TypedDict):
    conversations: list[dict[str, Any]]
    messages: list[dict[str, Any]]


@tmp_to_root_org()
def apply_audit_projection(data: AuditProjection, revision: int) -> None:
    """Called under the runtime-store row lock, inside its commit transaction."""
    cutoff = timezone.now() - timedelta(days=get_log_keep_day('TERMINAL_SESSION_KEEP_DURATION'))
    # Kael includes the latest message with each backfilled conversation.
    recent_ids = {m['conversation_id'] for m in data['messages'] if m['date_created'] >= cutoff}
    for item in data['conversations']:
        if item['date_updated'] < cutoff and item['id'] not in recent_ids:
            continue
        values = dict(item)
        pk = values.pop('id')
        existing = AuditConversation.objects.filter(pk=pk).first()
        if existing and (
            existing.org_id != values['org_id'] or existing.subject_id != values['subject_id']
        ):
            raise ValidationError('An audit conversation cannot change its organization or owner.')
        session_id = values.pop('session_id', None)
        if session_id and not (existing and existing.session_id):
            profile = values.get('profile')
            if profile == 'terminal' or (profile == 'sql' and Session.objects.filter(
                pk=session_id, type=SessionType.db_workbench,
                org_id=values['org_id'], user_id=str(values['subject_id']),
            ).exists()):
                values['session_id'] = session_id
        values['title'] = sanitize_audit_text(values.get('title', ''))
        AuditConversation.objects.update_or_create(pk=pk, defaults={**values, 'source_revision': revision})

    # Kael sends the remaining messages in batches. Their conversations may have been
    # skipped during backfill or deleted by a cleanup between commits.
    ids = {item['conversation_id'] for item in data['messages']}
    org_ids = dict(AuditConversation.objects.filter(pk__in=ids).values_list('pk', 'org_id'))
    for item in data['messages']:
        org_id = org_ids.get(item['conversation_id'])
        if org_id is None:
            continue
        values = dict(item)
        pk = values.pop('id')
        existing = AuditMessage.objects.filter(pk=pk).first()
        if existing and existing.conversation_id != values['conversation_id']:
            raise ValidationError('An audit message cannot change its conversation.')
        values['org_id'] = org_id
        for field in ('content', 'error'):
            values[field] = sanitize_audit_text(values.get(field, ''))
        AuditMessage.objects.update_or_create(pk=pk, defaults={**values, 'source_revision': revision})
