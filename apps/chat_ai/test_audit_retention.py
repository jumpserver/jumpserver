import base64
import hashlib
import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from audits.tasks import clean_expired_ai_conversations, clean_expired_session_period
from chat_ai.api.audit import ConversationAuditViewSet
from chat_ai.api.runtime_store import RuntimeStoreView, _commit_integrity, _record_hash
from chat_ai.const import RUNTIME_STORE_KEY
from chat_ai.models import AuditConversation, AuditMessage, RuntimeStore, RuntimeStoreRecord
from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org


def conversation(created: datetime) -> dict[str, str]:
    return {
        'id': str(uuid4()), 'org_id': str(Organization.DEFAULT_ID), 'subject_id': str(uuid4()),
        'title': 'History', 'date_created': created.isoformat(), 'date_updated': created.isoformat(),
    }


def message(parent: dict[str, str], role: str, created: datetime) -> dict[str, str]:
    return {
        'id': str(uuid4()), 'conversation_id': parent['id'], 'role': role,
        'content': 'token=private', 'date_created': created.isoformat(),
    }


@transaction.atomic
def commit(
    conversations: Sequence[dict[str, str]] = (), messages: Sequence[dict[str, str]] = (),
) -> Response:
    """Submit one signed Kael commit through the real validation and journal transaction."""
    store, _ = RuntimeStore.objects.get_or_create(key=RUNTIME_STORE_KEY)
    payload = b'opaque runtime delta'
    record = json.dumps({
        'version': 1, 'created_at': timezone.now().isoformat(),
        'payload': base64.b64encode(payload).decode(), 'checksum': hashlib.sha256(payload).hexdigest(),
        'audit': {'version': 1, 'conversations': conversations, 'messages': messages},
    })
    commit_id, secret = uuid4(), b'test'
    request = APIRequestFactory().post('/api/v1/chat-ai/runtime-store/', {
        'commit_id': str(commit_id), 'expected_revision': store.revision, 'snapshot': False,
        'record': record, 'integrity': _commit_integrity(secret, commit_id, store.revision, False, _record_hash(record)),
    }, format='json')
    view = RuntimeStoreView.as_view(authentication_classes=(), permission_classes=(), throttle_classes=())
    with patch('chat_ai.api.runtime_store._request_access_key_secret', return_value=secret):
        return view(request)


@transaction.atomic
def audit_view(pk: str | None = None) -> Response:
    view = ConversationAuditViewSet.as_view(
        {'get': 'retrieve' if pk else 'list'}, permission_classes=(), authentication_classes=(),
        throttle_classes=(), pagination_class=None,
    )
    request = APIRequestFactory().get('/api/v1/chat-ai/audit/conversations/')
    with tmp_to_org(Organization.default()), patch('chat_ai.api.audit.create_or_update_operate_log'):
        return view(request, **({'pk': pk} if pk else {}))


@override_settings(TERMINAL_SESSION_KEEP_DURATION=30)
class AuditRetentionTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_root_org())
        self.now = timezone.now()
        self.cutoff = self.now - timedelta(days=30)
        self.old = self.now - timedelta(days=31)
        self.header = conversation(self.old)
        self.question = message(self.header, 'user', self.old)
        self.reply = message(self.header, 'assistant', self.now - timedelta(days=1))

    def test_batch_cleanup_keeps_recent_updates_or_messages_across_organizations(self) -> None:
        empty = conversation(self.old)
        updated = dict(conversation(self.old), date_updated=self.cutoff.isoformat())
        updated_empty = dict(conversation(self.old), date_updated=self.now.isoformat())
        other = dict(conversation(self.cutoff - timedelta(microseconds=1)), org_id=str(uuid4()))
        boundary = conversation(self.cutoff)
        current = conversation(self.now)
        retained = [updated, updated_empty, other, boundary, current, self.header]
        messages = [
            self.question, self.reply, message(other, 'assistant', self.cutoff), message(updated, 'user', self.old),
            message(boundary, 'user', self.cutoff), message(current, 'user', self.now),
        ]
        with override_settings(TERMINAL_SESSION_KEEP_DURATION=60):
            self.assertEqual(commit([empty, *retained], messages).status_code, 201)
        self.assertEqual(AuditConversation.objects.count(), len(retained) + 1)
        with tmp_to_org(Organization.default()):
            clean_expired_ai_conversations(self.cutoff, batch_size=1)
            clean_expired_ai_conversations(self.cutoff, batch_size=1)
        self.assertCountEqual(
            [str(pk) for pk in AuditConversation.objects.values_list('pk', flat=True)],
            [c['id'] for c in retained],
        )
        self.assertCountEqual(AuditMessage.objects.values_list('id', flat=True), [m['id'] for m in messages])

    def test_scheduled_cleanup_removes_expired_history_without_changing_kael_history(self) -> None:
        reply = message(self.header, 'assistant', self.old)
        for task in ('delete_expired_commands_by_day', 'remove_files_by_days', 'find_and_delete_empty_dirs'):
            self.enterContext(patch(f'audits.tasks.{task}'))
        with override_settings(TERMINAL_SESSION_KEEP_DURATION=60):
            self.assertEqual(commit([self.header], [self.question, reply]).status_code, 201)
            clean_expired_session_period()
        self.assertEqual(audit_view(self.header['id']).data['message_count'], 2)
        record = RuntimeStoreRecord.objects.get().record
        clean_expired_session_period()
        self.assertEqual(RuntimeStoreRecord.objects.get().record, record)
        self.assertEqual(RuntimeStore.objects.get(key=RUNTIME_STORE_KEY).revision, 1)
        self.assertEqual(audit_view().data, [])
        self.assertEqual(audit_view(self.header['id']).status_code, 404)
        self.assertEqual(commit([self.header], [reply]).status_code, 201)
        self.assertEqual(commit(messages=[self.question]).status_code, 201)
        self.assertFalse(AuditConversation.objects.exists())
        self.assertFalse(AuditMessage.objects.exists())

        # A later backfill uses the retention period in effect at that time.
        with override_settings(TERMINAL_SESSION_KEEP_DURATION=60):
            self.assertEqual(commit([self.header]).status_code, 201)
            self.assertEqual(commit(messages=[self.question]).status_code, 201)
            self.assertEqual(commit(messages=[reply]).status_code, 201)
        self.assertEqual(audit_view(self.header['id']).data['message_count'], 2)

    def test_followup_recreates_a_cleaned_conversation(self) -> None:
        with override_settings(TERMINAL_SESSION_KEEP_DURATION=60):
            self.assertEqual(commit([self.header], [self.question]).status_code, 201)
        clean_expired_ai_conversations(self.cutoff)
        self.assertFalse(AuditConversation.objects.exists())
        reopened = dict(self.header, date_updated=self.now.isoformat())
        question = message(reopened, 'user', self.now)
        reply = message(reopened, 'assistant', self.now)
        self.assertEqual(commit([reopened], [question]).status_code, 201)
        self.assertEqual(commit([reopened], [reply]).status_code, 201)
        self.assertEqual(audit_view(reopened['id']).data['message_count'], 2)
        self.assertEqual(AuditConversation.objects.get().date_created, self.old)

    def test_interrupted_backfill_skips_expired_conversations_in_mixed_batches(self) -> None:
        current = conversation(self.now - timedelta(days=2))
        expired = conversation(self.old)
        latest = [message(current, 'user', self.now), self.reply, message(expired, 'assistant', self.old)]
        older = [dict(self.question, id=f'{i:03d}') for i in range(50)]
        for attempt in range(3):
            self.assertEqual(commit([current, self.header, expired], latest).status_code, 201)
            clean_expired_ai_conversations(self.cutoff)
            if attempt == 0:
                continue  # Restart before the older messages arrive.
            self.assertEqual(commit(messages=older).status_code, 201)
            self.assertEqual(AuditConversation.objects.count(), 2)
            self.assertEqual(AuditConversation.objects.get(pk=self.header['id']).date_updated, self.old)
            self.assertEqual(audit_view(self.header['id']).data['message_count'], 51)
            self.assertEqual(audit_view(current['id']).data['message_count'], 1)

    def test_backfill_includes_the_exact_cutoff(self) -> None:
        boundary = dict(self.header, date_updated=self.cutoff.isoformat())
        other = conversation(self.old)
        with patch('chat_ai.audit.timezone.now', return_value=self.now):
            self.assertEqual(commit([boundary]).status_code, 201)
            self.assertEqual(commit([other], [message(other, 'user', self.cutoff)]).status_code, 201)
        self.assertEqual(commit(messages=[self.question]).status_code, 201)
        self.assertEqual(audit_view(boundary['id']).data['message_count'], 1)
        self.assertEqual(audit_view(other['id']).data['message_count'], 1)

    def test_missing_parent_skips_only_its_messages_and_commits_the_journal(self) -> None:
        current = conversation(self.now)
        question = message(current, 'user', self.now)
        missing = message(conversation(self.now), 'assistant', self.now)
        self.assertEqual(commit([current]).status_code, 201)
        self.assertEqual(commit(messages=[missing, question]).status_code, 201)
        self.assertEqual(commit(messages=[missing]).status_code, 201)
        self.assertEqual(AuditMessage.objects.get().pk, question['id'])
        self.assertEqual(RuntimeStoreRecord.objects.count(), 3)
        self.assertEqual(RuntimeStore.objects.get(key=RUNTIME_STORE_KEY).revision, 3)

    def test_retained_conversations_and_messages_still_validate_ownership(self) -> None:
        current = conversation(self.now)
        other = conversation(self.now)
        question = message(current, 'user', self.now)
        self.assertEqual(commit([current, other], [question]).status_code, 201)
        for key in ('org_id', 'subject_id'):
            self.assertEqual(commit([{**current, key: str(uuid4())}]).status_code, 400)
        self.assertEqual(commit(messages=[dict(question, conversation_id=other['id'])]).status_code, 400)
        self.assertEqual(AuditMessage.objects.get().content, '[REDACTED]')
        self.assertEqual(RuntimeStoreRecord.objects.count(), 1)

    def test_cleanup_failure_keeps_the_conversation_and_messages(self) -> None:
        with override_settings(TERMINAL_SESSION_KEEP_DURATION=60):
            self.assertEqual(commit([self.header], [self.question]).status_code, 201)
        with (
            patch('audits.tasks.delete_audit_records_in_batches', side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            clean_expired_ai_conversations(self.cutoff)
        self.assertEqual(AuditConversation.objects.count(), 1)
        self.assertEqual(AuditMessage.objects.count(), 1)


@skipUnlessDBFeature('has_select_for_update')
@override_settings(TERMINAL_SESSION_KEEP_DURATION=30)
class AuditRetentionConcurrencyTests(TransactionTestCase):
    def test_cleanup_racing_message_batch_skips_only_expired_conversation(self) -> None:
        now = timezone.now()
        cutoff = now - timedelta(days=30)
        old = cutoff - timedelta(days=1)
        expired = conversation(old)
        current = conversation(old)
        with override_settings(TERMINAL_SESSION_KEEP_DURATION=60):
            self.assertEqual(commit([expired, current]).status_code, 201)
        barrier = Barrier(2, timeout=10)

        def cleanup() -> None:
            try:
                barrier.wait()
                clean_expired_ai_conversations(cutoff)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(cleanup)
            barrier.wait()
            replies = [message(expired, 'assistant', old), message(current, 'assistant', now)]
            self.assertEqual(commit([current], replies).status_code, 201)
            future.result(timeout=15)
        self.assertEqual(commit(messages=[message(current, 'user', old)]).status_code, 201)
        with tmp_to_root_org():
            self.assertEqual(str(AuditConversation.objects.get().pk), current['id'])
            self.assertCountEqual(AuditMessage.objects.values_list('role', flat=True), ['user', 'assistant'])
