from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from chat_ai.api.audit import ConversationAuditViewSet
from chat_ai.models import AuditConversation
from chat_ai.test_audit_retention import audit_view, commit, conversation, message
from orgs.models import Organization
from orgs.utils import tmp_to_org
from terminal.api.session.command import CommandViewSet
from terminal.models import Command, CommandStorage
from users.models import User


class SessionAuditTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_org(Organization.default()))
        self.now = timezone.now()
        self.sid = str(uuid4())
        self.header = dict(conversation(self.now), profile='terminal', session_id=self.sid)
        self.auditor = User(username='auditor')

    def list_rows(
        self, view: type[ConversationAuditViewSet | CommandViewSet],
        *, allow_ai: bool = True, **params: str,
    ) -> Response:
        request = APIRequestFactory().get('/', {'limit': '10', **params})
        force_authenticate(request, user=self.auditor)
        endpoint = view.as_view({'get': 'list'}, throttle_classes=())
        with patch.object(self.auditor, 'has_perm', side_effect=lambda p, obj=None: (
            p != 'chat_ai.view_auditconversation' or allow_ai
        )):
            return endpoint(request)

    def test_multiple_conversations_per_session_and_visibility(self) -> None:
        second = dict(self.header, id=str(uuid4()))
        other = conversation(self.now)
        rows = [self.header, second, other]
        self.assertEqual(commit(rows).status_code, 201)
        self.assertEqual(commit(messages=[message(row, 'user', self.now) for row in rows]).status_code, 201)
        result = self.list_rows(ConversationAuditViewSet, session_id=self.sid).data
        self.assertCountEqual([r['id'] for r in result['results']], [self.header['id'], second['id']])
        self.assertEqual(result['results'][0]['session_id'], self.sid)
        self.assertEqual(audit_view(second['id']).data['session_id'], self.sid)
        self.assertIsNone(audit_view(other['id']).data['session_id'])
        self.assertEqual(self.list_rows(ConversationAuditViewSet, allow_ai=False).status_code, 403)

    def test_non_terminal_conversation_ignores_session_id(self) -> None:
        self.assertEqual(commit([dict(self.header, profile='file')]).status_code, 201)
        self.assertIsNone(AuditConversation.objects.get().session_id)

    def test_conversation_keeps_its_first_terminal_session(self) -> None:
        without_session = self.header.copy()
        without_session.pop('session_id')
        other = dict(self.header, session_id=str(uuid4()))
        for row in (without_session, self.header, without_session, other):
            self.assertEqual(commit([row]).status_code, 201)
        self.assertEqual(str(AuditConversation.objects.get().session_id), self.sid)

    def test_ai_commands_are_filtered_by_session_before_pagination(self) -> None:
        CommandStorage.objects.get_or_create(name='default', defaults={'type': 'server'})
        for offset, (sid, user) in enumerate((
            (self.sid, 'operator - AI'), (self.sid, 'operator - AI'), (self.sid, 'operator'),
            (self.sid, 'operator - AI assistant'), (str(uuid4()), 'operator - AI'),
        )):
            Command.objects.create(session=sid, user=user, timestamp=int(self.now.timestamp()) + offset, input=str(offset))
        self.assertEqual(self.list_rows(CommandViewSet, session_id=self.sid).data['count'], 4)
        result = self.list_rows(CommandViewSet, session_id=self.sid, ai_only='1', limit='1').data
        self.assertEqual(result['count'], 2)
        self.assertEqual(result['results'][0]['input'], '1')
        self.assertEqual(self.list_rows(CommandViewSet, ai_only='1').status_code, 400)
