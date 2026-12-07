from uuid import uuid4

from django.test import SimpleTestCase, TestCase
from django.utils.translation import override

from accounts.models import Account
from assets.models import Asset, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org
from terminal.models import Session, Terminal
from terminal.serializers import MySessionSerializer, SessionSerializer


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


class MySessionAccountTests(TestCase):
    def test_translates_virtual_names_and_preserves_stored_accounts(self) -> None:
        self.enterContext(tmp_to_org(Organization.default()))
        platform = Platform.objects.create(name='Session test Linux', category='host', type='linux')
        asset = Asset.objects.create(name='Server', address='192.0.2.1', platform=platform)
        account = Account.objects.create(asset=asset, name='手动输入', username='root')
        account_id = str(account.pk)
        sessions = [
            Session(account=name, account_id=pk, is_finished=True, cmd_amount=0)
            for name, pk in [
                ('手动输入(ops(test))', str(uuid4())), ('同名帳號(alice)', str(uuid4())),
                ('動的コード(alice)', str(uuid4())), ('手动输入(root)', account_id),
                ('root(root)', ''), ('手动输入', ''),
            ]
        ]
        with override('en'):
            for deleted in (False, True):
                if deleted:
                    account.delete()
                rows = MySessionSerializer(sessions, many=True).data
                self.assertEqual([row['account_display'] for row in rows], [
                    'Manual Input(ops(test))', 'Same-Name Account(alice)', 'Same-Name Account(alice)',
                    '手动输入(root)', 'root(root)', '手动输入',
                ])
                self.assertEqual([row['account'] for row in rows], [s.account for s in sessions])
