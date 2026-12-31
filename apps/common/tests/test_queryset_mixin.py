from types import SimpleNamespace
from uuid import uuid4

from django.db.models import Count, Max, Q, QuerySet
from django.test import TestCase
from django.utils import timezone

from chat_ai.models import AuditConversation, AuditMessage
from common.api.mixin import QuerySetMixin
from orgs.models import Organization
from orgs.utils import tmp_to_org


class QuerySetMixinAnnotationTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.objects.create(name=f'qs-mixin-{uuid4().hex[:8]}')
        self.enterContext(tmp_to_org(self.org))
        now = timezone.now()
        self.conversation = AuditConversation.objects.create(
            id=uuid4(),
            org_id=str(self.org.id),
            subject_id=uuid4(),
            title='Assistant only',
            date_created=now,
            date_updated=now,
            source_revision=1,
        )
        AuditMessage.objects.create(
            id=str(uuid4()),
            org_id=str(self.org.id),
            conversation=self.conversation,
            role='assistant',
            content='hello',
            date_created=now,
            source_revision=1,
        )

    def _annotated_queryset(self) -> QuerySet[AuditConversation]:
        return AuditConversation.objects.filter(org_id=str(self.org.id)).annotate(
            message_count=Count('messages'),
            question_count=Count('messages', filter=Q(messages__role='user')),
            last_question_at=Max('messages__date_created', filter=Q(messages__role='user')),
        )

    def test_preserve_queryset_annotations_keeps_none_values(self) -> None:
        queryset = self._annotated_queryset()
        original_page = list(queryset)
        refreshed_page = list(AuditConversation.objects.filter(id=self.conversation.id))

        QuerySetMixin._preserve_queryset_annotations(queryset, original_page, refreshed_page)

        self.assertEqual(refreshed_page[0].__dict__['message_count'], 1)
        self.assertEqual(refreshed_page[0].__dict__['question_count'], 0)
        self.assertIn('last_question_at', refreshed_page[0].__dict__)
        self.assertIsNone(refreshed_page[0].__dict__['last_question_at'])

    def test_preserve_queryset_annotations_does_not_overwrite_eager_loaded_values(self) -> None:
        queryset = self._annotated_queryset()
        original_page = list(queryset)
        refreshed_page = list(AuditConversation.objects.filter(id=self.conversation.id))
        setattr(refreshed_page[0], 'message_count', 99)

        QuerySetMixin._preserve_queryset_annotations(queryset, original_page, refreshed_page)

        self.assertEqual(refreshed_page[0].__dict__['message_count'], 99)
        self.assertEqual(refreshed_page[0].__dict__['question_count'], 0)

    def test_preserve_queryset_annotations_ignores_non_queryset_inputs(self) -> None:
        refreshed_page = list(AuditConversation.objects.filter(id=self.conversation.id))
        QuerySetMixin._preserve_queryset_annotations(
            SimpleNamespace(), refreshed_page, refreshed_page,
        )
        self.assertNotIn('message_count', refreshed_page[0].__dict__)
