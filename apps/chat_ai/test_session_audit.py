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
from orgs.utils import tmp_to_org, tmp_to_root_org
from terminal.const import SessionType
from terminal.models import Session
from users.models import User


class SessionAuditTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_org(Organization.default()))
        self.now = timezone.now()
        self.sid = str(uuid4())
        self.header = dict(conversation(self.now), profile='terminal', session_id=self.sid)
        self.auditor = User(username='auditor')

    def list_conversations(self, *, allow_ai: bool = True, **params: str) -> Response:
        request = APIRequestFactory().get('/', {'limit': '10', **params})
        force_authenticate(request, user=self.auditor)
        endpoint = ConversationAuditViewSet.as_view({'get': 'list'}, throttle_classes=())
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
        result = self.list_conversations(session_id=self.sid).data
        self.assertCountEqual([r['id'] for r in result['results']], [self.header['id'], second['id']])
        self.assertEqual(result['results'][0]['session_id'], self.sid)
        self.assertEqual(audit_view(second['id']).data['session_id'], self.sid)
        self.assertIsNone(audit_view(other['id']).data['session_id'])
        self.assertEqual(self.list_conversations(allow_ai=False).status_code, 403)

    def test_file_conversation_ignores_session_id(self) -> None:
        self.assertEqual(commit([dict(self.header, profile='file')]).status_code, 201)
        self.assertIsNone(AuditConversation.objects.get().session_id)

    def test_sql_conversation_binds_only_the_first_owned_workbench_session(self) -> None:
        row = dict(self.header, profile='sql', assistant='sql')
        owner = row['subject_id']
        session = Session.objects.create(type=SessionType.db_workbench, user_id=owner)
        other = Session.objects.create(type=SessionType.db_workbench, user_id=owner)
        normal = Session.objects.create(user_id=owner)
        with tmp_to_root_org():
            invalid = [
                dict(row, id=str(uuid4()), session_id=str(session.pk), subject_id=str(uuid4())),
                dict(row, id=str(uuid4()), session_id=str(session.pk), org_id=str(uuid4())),
                dict(row, id=str(uuid4()), session_id=str(normal.pk)),
            ]
            self.assertEqual(commit(invalid).status_code, 201)
            self.assertEqual(AuditConversation.objects.filter(session_id=None).count(), len(invalid))

        row['session_id'] = str(session.pk)
        self.assertEqual(commit([row], [message(row, 'user', self.now)]).status_code, 201)
        self.assertEqual(commit([dict(row, session_id=str(other.pk))]).status_code, 201)
        self.assertEqual(audit_view(row['id']).data['session_id'], str(session.pk))
        results = self.list_conversations(session_id=str(session.pk)).data['results']
        self.assertEqual([item['id'] for item in results], [row['id']])

    def test_conversation_keeps_its_first_terminal_session(self) -> None:
        without_session = self.header.copy()
        without_session.pop('session_id')
        other = dict(self.header, session_id=str(uuid4()))
        for row in (without_session, self.header, without_session, other):
            self.assertEqual(commit([row]).status_code, 201)
        self.assertEqual(str(AuditConversation.objects.get().session_id), self.sid)
