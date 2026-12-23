from unittest.mock import patch
from uuid import UUID, uuid4

from django.test import TestCase
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from chat_ai.api.audit import ConversationAuditViewSet
from chat_ai.models import AuditConversation, AuditMessage
from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org


class ConversationAuditOrganizationScopeTests(TestCase):
    def setUp(self) -> None:
        self.default_org = Organization.default()
        self.other_org = Organization.objects.create(name='Other audit organization')
        Organization.expire_orgs_mapping()

    def create_conversation(self, org: Organization, title: str) -> AuditConversation:
        now = timezone.now()
        with tmp_to_root_org():
            conversation = AuditConversation.objects.create(
                id=uuid4(), org_id=org.id, subject_id=uuid4(), title=title,
                date_created=now, date_updated=now, source_revision=1,
            )
            AuditMessage.objects.create(
                id=str(uuid4()), org_id=org.id, conversation=conversation,
                role='user', content='question', date_created=now, source_revision=1,
            )
        return conversation

    def request_view(
        self, action: str, org: Organization, pk: UUID | None = None,
    ) -> Response:
        view = ConversationAuditViewSet.as_view(
            {'get': action}, permission_classes=(), authentication_classes=(),
            throttle_classes=(), pagination_class=None,
        )
        request = APIRequestFactory().get('/api/v1/chat-ai/audit/conversations/')
        with tmp_to_org(org), patch('chat_ai.api.audit.create_or_update_operate_log'):
            return view(request, **({'pk': pk} if pk else {}))

    def list_ids(self, org: Organization) -> list[str]:
        response = self.request_view('list', org)
        self.assertEqual(response.status_code, 200)
        return [row['id'] for row in response.data]

    def test_default_org_only_sees_own_org_conversations(self) -> None:
        own = self.create_conversation(self.default_org, 'Own')
        other = self.create_conversation(self.other_org, 'Other')

        self.assertEqual(self.list_ids(self.default_org), [str(own.id)])
        detail = self.request_view('retrieve', self.default_org, own.id)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data['message_count'], 1)
        self.assertEqual(detail.data['messages'][0]['content'], 'question')

    def test_root_org_sees_and_retrieves_child_org_conversations(self) -> None:
        default = self.create_conversation(self.default_org, 'Default')
        other = self.create_conversation(self.other_org, 'Other')

        self.assertCountEqual(
            self.list_ids(Organization.root()), [str(default.id), str(other.id)],
        )
        detail = self.request_view('retrieve', Organization.root(), other.id)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data['message_count'], 1)
        self.assertEqual(detail.data['messages'][0]['content'], 'question')

    def test_non_root_org_cannot_retrieve_other_org_conversation(self) -> None:
        other = self.create_conversation(self.other_org, 'Other')

        response = self.request_view('retrieve', self.default_org, other.id)

        self.assertEqual(response.status_code, 404)
