from __future__ import annotations

from unittest.mock import Mock, patch

from django.db import transaction
from django.test import TestCase, override_settings
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.api.automations.check_account import AccountRiskViewSet
from accounts.automations.check_account.manager import CheckAccountManager, CheckRepeatHandler
from accounts.models import Account, AccountRisk, AutomationExecution, RepeatedPasswordMember, RiskChoice
from assets.models import Asset, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org
from users.models import User


@override_settings(XPACK_LICENSE_IS_VALID=True)
class RepeatedPasswordTests(TestCase):
    def setUp(self) -> None:
        org = Organization.objects.create(name='Risk test organization')
        self.addCleanup(Organization.expire_orgs_mapping)
        self.enterContext(tmp_to_org(org))
        self.target = self.asset('Target')
        self.peer = self.asset('Peer')
        self.anchor = self.account(self.target, 'source', 'shared-test-value')
        self.account(self.peer, 'peer-one', 'shared-test-value')
        self.account(self.peer, 'peer-two', 'shared-test-value')
        self.account(self.target, 'other-group', 'second-test-value')
        self.account(self.peer, 'other-peer', 'second-test-value')
        self.account(self.target, 'empty', '')
        self.account(self.target, 'unique', 'unique-test-value')
        self.account(self.peer, 'outside-only-1', 'outside-test-value')
        self.account(self.peer, 'outside-only-2', 'outside-test-value')
        self.other_org = Organization.objects.create(name='Other organization')
        with tmp_to_org(self.other_org):
            self.account(self.asset('Other asset'), 'other-org-peer', 'shared-test-value')

    @staticmethod
    def asset(name: str) -> Asset:
        return Asset.objects.create(name=name, address='192.0.2.1', platform_id=Platform.default())

    @staticmethod
    def account(asset: Asset, username: str, secret: str) -> Account:
        return Account.objects.create(asset=asset, username=username, name=username, secret=secret)

    def scan(self) -> AutomationExecution:
        execution = AutomationExecution.objects.create(snapshot={
            'assets': [str(self.target.pk)], 'type': 'check_account', 'engines': ['check_account_repeat']
        })
        manager = CheckAccountManager(execution)
        manager.pre_run()
        with patch.object(CheckRepeatHandler, 'scan_batch_size', 2):
            manager.run_checks()
        return execution

    def peers(self, risk: AccountRisk, permissions: set[str] | None = None, **params: int) -> Response:
        if permissions is None:
            permissions = {'accounts.view_accountrisk', 'accounts.view_account', 'assets.view_asset'}
        request = APIRequestFactory().get('/peers/', params)
        user = Mock(spec=User, is_anonymous=False)
        user.has_perms.side_effect = lambda required: set(required) <= permissions
        force_authenticate(request, user=user)
        with transaction.atomic():
            return AccountRiskViewSet.as_view({'get': 'repeated_accounts'})(request, pk=str(risk.pk))

    def test_only_matching_visible_peers_are_returned(self) -> None:
        execution = self.scan()
        risk = AccountRisk.objects.get(account=self.anchor)
        self.assertEqual(AccountRisk.objects.count(), 2)
        self.assertEqual(RepeatedPasswordMember.objects.filter(execution=execution).count(), 5)
        first = self.peers(risk, limit=1).data
        self.assertEqual(first['count'], 2)
        self.assertEqual(first['results'], [{'asset': 'Peer', 'username': 'peer-one'}])
        self.assertEqual(self.peers(risk, limit=1, offset=1).data['results'], [
            {'asset': 'Peer', 'username': 'peer-two'}
        ])
        self.assertFalse(first['requires_rescan'])
        for missing in ('assets.view_asset', 'accounts.view_account'):
            perms = {'accounts.view_accountrisk', 'assets.view_asset', 'accounts.view_account'} - {missing}
            hidden = self.peers(risk, perms).data
            self.assertEqual((hidden['count'], hidden['results'], hidden['requires_rescan']), (0, [], False))
        self.assertEqual(self.peers(risk, set()).status_code, 403)
        with tmp_to_org(self.other_org):
            self.assertEqual(self.peers(risk).status_code, 404)

    def test_old_record_rescan_rotation_and_retention(self) -> None:
        risk = AccountRisk.objects.create(
            account=self.anchor, asset=self.target, username=self.anchor.username, risk=RiskChoice.repeated_password
        )
        self.assertTrue(self.peers(risk).data['requires_rescan'])
        first = self.scan()
        self.assertEqual(self.peers(risk).data['count'], 2)
        self.anchor.secret = 'second-test-value'
        self.anchor.save()
        second = self.scan()
        self.assertEqual([row['username'] for row in self.peers(risk).data['results']], ['other-peer', 'other-group'])
        first.delete()
        self.assertFalse(self.peers(risk).data['requires_rescan'])
        second.delete()
        self.assertTrue(self.peers(risk).data['requires_rescan'])
        self.anchor.secret = 'rotated-unique-test-value'
        self.anchor.save()
        self.scan()
        self.assertFalse(AccountRisk.objects.filter(pk=risk.pk).exists())
