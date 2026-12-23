from datetime import timedelta
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from chat_ai.api.audit import ConversationAuditViewSet
from chat_ai.models import AuditConversation, AuditMessage
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


class ConversationAuditPaginationTests(TestCase):
    url = '/api/v1/chat-ai/audit/conversations/'

    def setUp(self) -> None:
        self.org = Organization.objects.create(name=f'chat-ai-audit-{uuid4().hex[:8]}')
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(username='chat-ai-auditor', name='Auditor')
        self.org.add_member(self.user, role=BuiltinRole.org_auditor)
        self.factory = APIRequestFactory()

        now = timezone.now().replace(microsecond=0)
        self.first_question_at = now - timedelta(minutes=10)
        self.second_question_at = now - timedelta(minutes=5)
        self.older_question_at = now - timedelta(minutes=30)

        self.newer_conversation = AuditConversation.objects.create(
            id=uuid4(),
            org_id=str(self.org.id),
            subject_id=self.user.id,
            subject_name=self.user.name,
            subject_username=self.user.username,
            title='Newer conversation',
            date_created=now - timedelta(minutes=15),
            date_updated=now,
            source_revision=1,
        )
        AuditMessage.objects.bulk_create([
            AuditMessage(
                id=str(uuid4()),
                org_id=str(self.org.id),
                conversation=self.newer_conversation,
                role='user',
                content='first question',
                date_created=self.first_question_at,
                source_revision=1,
            ),
            AuditMessage(
                id=str(uuid4()),
                org_id=str(self.org.id),
                conversation=self.newer_conversation,
                role='assistant',
                content='first answer',
                date_created=now - timedelta(minutes=9),
                source_revision=1,
            ),
            AuditMessage(
                id=str(uuid4()),
                org_id=str(self.org.id),
                conversation=self.newer_conversation,
                role='user',
                content='second question',
                date_created=self.second_question_at,
                source_revision=1,
            ),
        ])

        self.older_conversation = AuditConversation.objects.create(
            id=uuid4(),
            org_id=str(self.org.id),
            subject_id=self.user.id,
            subject_name=self.user.name,
            subject_username=self.user.username,
            title='Older conversation',
            date_created=now - timedelta(minutes=40),
            date_updated=now - timedelta(minutes=20),
            source_revision=1,
        )
        AuditMessage.objects.create(
            id=str(uuid4()),
            org_id=str(self.org.id),
            conversation=self.older_conversation,
            role='user',
            content='older question',
            date_created=self.older_question_at,
            source_revision=1,
        )

    def _list(self, **params: str | int) -> Any:
        request = self.factory.get(self.url, params)
        force_authenticate(request, user=self.user)
        response = ConversationAuditViewSet.as_view({'get': 'list'})(request)
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_list_without_limit_includes_annotated_stats(self) -> None:
        data = self._list()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]['id'], str(self.newer_conversation.id))
        self.assertEqual(data[0]['message_count'], 3)
        self.assertEqual(data[0]['question_count'], 2)
        self.assertIsNotNone(data[0]['last_question_at'])
        self.assertEqual(data[1]['id'], str(self.older_conversation.id))
        self.assertEqual(data[1]['message_count'], 1)
        self.assertEqual(data[1]['question_count'], 1)
        self.assertIsNotNone(data[1]['last_question_at'])

    def test_list_with_limit_preserves_annotated_stats(self) -> None:
        unpaginated = self._list()
        paginated = self._list(limit=10, offset=0)
        self.assertIsInstance(paginated, dict)
        self.assertEqual(paginated['count'], 2)
        self.assertEqual(paginated['results'], unpaginated)

        first_page = self._list(limit=1, offset=0)
        second_page = self._list(limit=1, offset=1)
        self.assertEqual(first_page['results'], [unpaginated[0]])
        self.assertEqual(second_page['results'], [unpaginated[1]])

    def test_pagination_does_not_reload_conversations(self) -> None:
        view = ConversationAuditViewSet()
        view.action_map = {'get': 'list'}
        view.request = view.initialize_request(self.factory.get(self.url, {'limit': 1}))
        queryset = view.filter_queryset(view.get_queryset())

        with self.assertNumQueries(2):  # Count and fetch the annotated page.
            page = view.paginate_queryset(queryset)
        self.assertEqual(page, [self.newer_conversation])

    def test_retrieve_includes_annotated_stats(self) -> None:
        request = self.factory.get(f'{self.url}{self.newer_conversation.id}/')
        force_authenticate(request, user=self.user)
        with patch('chat_ai.api.audit.create_or_update_operate_log'):
            response = ConversationAuditViewSet.as_view({'get': 'retrieve'})(
                request, pk=str(self.newer_conversation.id),
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['message_count'], 3)
        self.assertEqual(response.data['question_count'], 2)
        self.assertIsNotNone(response.data['last_question_at'])
