from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from terminal.models import Session, Terminal
from terminal.serializers import SessionSerializer


class NecSessionTests(SimpleTestCase):
    def test_only_live_desktops_can_be_monitored(self) -> None:
        for protocol in ('vnc', 'svnc'):
            session = Session(terminal=Terminal(type='nec'), protocol=protocol, login_from='VT')
            self.assertTrue(session.can_join)
            session.type = 'sftp'
            self.assertFalse(session.can_join)
            session.type, session.is_finished = 'normal', True
            self.assertFalse(session.can_join)


class DatabaseWorkbenchSessionTests(SimpleTestCase):
    def test_mysql_workbench_and_cli_capabilities(self):
        terminal = Terminal(type='koko')
        for session_type, can_join in (('normal', True), ('db_workbench', False)):
            with self.subTest(session_type=session_type):
                serializer = SessionSerializer(data={'type': session_type}, partial=True)
                self.assertTrue(serializer.is_valid(), serializer.errors)
                session = Session(
                    terminal=terminal, protocol='mysql', login_from='WT',
                    has_replay=True, **serializer.validated_data,
                )
                self.assertEqual(session.type, session_type)
                self.assertEqual(session.can_join, can_join)
                self.assertTrue(session.can_terminate)
                self.assertTrue(session.can_replay())


class CommandSuggestionRiskTests(SimpleTestCase):
    def test_preview_uses_session_owner_and_first_matching_rule(self) -> None:
        from acls.models import CommandFilterACL, CommandGroup
        from terminal.api.session.session import SessionViewSet
        from users.models import User

        user = User(username='operator')
        session = Session()
        rules = []
        for action, priority, command in [('accept', 1, 'uptime'), ('reject', 5, 'uptime'), ('review', 1, 'whoami')]:
            rule = MagicMock(spec=CommandFilterACL)
            rule.action = action
            rule.match_order.return_value = (priority, 0, '')
            rule.command_groups.all.return_value = [CommandGroup(content=command)]
            rules.append(rule)
        request = APIRequestFactory().post('/', {'commands': ['uptime', 'whoami', 'pwd']}, format='json')
        force_authenticate(request, user=user)
        with (
            patch('terminal.api.session.session.get_object_or_404') as lookup,
            patch('terminal.api.session.session.tmp_to_org'),
            patch.object(CommandFilterACL, 'filter_queryset') as applicable,
        ):
            lookup.return_value = MagicMock(org_id=session.org_id)
            applicable.return_value.prefetch_related.return_value = rules
            response = SessionViewSet.as_view({'post': 'command_risks'}, **SessionViewSet.command_risks.kwargs)(
                request, pk=str(session.pk)
            )
        lookup.assert_called_once_with(Session.objects, pk=str(session.pk), user_id=user.pk, is_finished=False)
        self.assertEqual(response.data, ['low', 'high', 'low'])
