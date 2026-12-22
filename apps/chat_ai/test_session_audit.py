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
from terminal.api.session.command import CommandViewSet
from terminal.models import Command, CommandStorage, Session
from users.models import User


class SessionAuditTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_org(Organization.default()))
        self.now = timezone.now()
        self.session = Session.objects.create(user_id=str(uuid4()), user='operator', asset='db', account='admin')
        self.sid = str(self.session.pk)
        self.header = dict(conversation(self.now), profile='terminal', subject_id=self.session.user_id,
                           session_id=self.sid)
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

    def test_invalid_session_bindings_preserve_the_audit(self) -> None:
        rows = [dict(self.header, id=str(uuid4()), **change) for change in (
            {'subject_id': str(uuid4())}, {'org_id': str(uuid4())}, {'session_id': str(uuid4())}, {'profile': 'file'},
        )]
        self.assertEqual(commit(rows).status_code, 201)
        with tmp_to_root_org():
            self.assertEqual(AuditConversation.objects.filter(session_id__isnull=True).count(), len(rows))

    def test_backfill_binds_once_and_old_clients_cannot_clear_it(self) -> None:
        legacy = self.header.copy()
        legacy.pop('session_id')
        other = Session.objects.create(user_id=self.session.user_id)
        for row in (legacy, self.header, legacy, dict(self.header, session_id=str(other.pk))):
            self.assertEqual(commit([row]).status_code, 201)
        self.assertEqual(AuditConversation.objects.get().session_id, self.session.pk)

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
