from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

from django.db import transaction
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import resolve
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Account
from assets.models import Asset, Protocol
from orgs.utils import tmp_to_root_org
from perms.const import ActionChoices
from perms.models import AssetPermission
from rbac.models import Permission, Role, RoleBinding
from tickets.models import Ticket
from tickets.plugins import get_ticket_plugin
from tickets.tests import test_plugins, test_resource_adjustment, test_workflow_concurrency
from users.models import User


@override_settings(XPACK_LICENSE_IS_VALID=True, TICKETS_ENABLED=True,
                   TICKET_APPLY_ASSET_SCOPE='all', TICKET_AUTHORIZE_DEFAULT_TIME=2,
                   TICKET_AUTHORIZE_DEFAULT_TIME_UNIT='hour')
class ConnectionRequestTests(test_plugins.TicketPluginFixture):
    workflow = test_plugins.TicketPluginTests.workflow
    grant_query = test_resource_adjustment.ResourceAdjustmentTests.grant_query

    def setUp(self) -> None:
        super().setUp()
        role = Role.objects.create(name='Connection applicants', scope='system')
        role.permissions.add(Permission.objects.get(content_type__app_label='tickets', codename='view_ticket'))
        for user in (self.applicant, self.alice, self.outsider):
            RoleBinding.objects_raw.create(user=user, role=role, scope='system')
            user.expire_rbac_perms_cache()
        self.flow = self.workflow()
        Protocol.objects.create(asset=self.asset, name='ssh', port=22)
        Protocol.objects.create(asset=self.asset, name='rdp', port=3389)
        self.account = Account.objects.create(asset=self.asset, name='ops', username='ops', secret='hidden-secret')
        Account.objects.create(asset=self.asset, name='audit', username='audit')
        Account.objects.create(asset=self.asset, name='disabled', username='disabled', is_active=False)
        self.payload = {
            'workflow_id': str(self.flow.pk), 'accounts': ['ops'], 'protocol': 'ssh',
            'duration': 2, 'unit': 'hour', 'comment': 'Investigate',
        }

    def call(self, data: dict | None = None, user: User | None = None, **query: object) -> Response:
        path = f'/api/v1/tickets/connection-requests/{self.asset.pk}/'
        factory = APIRequestFactory()
        params = {'org_id': self.org.pk, **query}
        request = (factory.get(path, params) if data is None else
                   factory.post(path, data, format='json', QUERY_STRING=f'org_id={params["org_id"]}'))
        force_authenticate(request, user or self.applicant)
        match = resolve(path)
        # APIRequestFactory skips Django's request transaction. Isolate DRF's rollback on 4xx.
        with tmp_to_root_org(), transaction.atomic():
            return match.func(request, **match.kwargs)

    def test_ungranted_link_options_and_explicit_grant(self) -> None:
        response = self.call()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response.data['accounts'], ['audit', 'ops'])
        self.assertEqual(response.data['protocols'], ['rdp', 'ssh'])
        self.assertEqual(response.data['duration'], 2)
        self.assertEqual(response.data['unit'], 'hour')
        self.assertIn(str(self.flow.pk), [flow['id'] for flow in response.data['workflows']])
        self.assertNotIn('hidden-secret', str(response.data))
        self.assertFalse(Ticket.objects.exists())
        submitted = self.call(self.payload)
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(submitted.data['state'], 'pending')
        ticket = Ticket.objects.get()
        self.assertEqual(ticket.applicant, self.applicant)
        self.assertEqual(ticket.comment, 'Investigate')
        self.assertEqual(submitted.data['ticket']['id'], str(ticket.pk))
        self.assertEqual(submitted.data['ticket']['accounts'], ['ops'])
        self.assertEqual(submitted.data['ticket']['protocols'], ['ssh'])
        self.assertEqual(submitted.data['ticket']['date_start'], ticket.request_data['apply_date_start'])
        self.assertEqual(submitted.data['ticket']['date_expired'], ticket.request_data['apply_date_expired'])
        self.assertNotIn('reapply', submitted.data['ticket'])
        self.assertEqual(submitted.data['ticket']['assignees'], [str(self.alice)])
        self.assertEqual(submitted.data['ticket']['url'], f'/ui/#/tickets/tickets/{ticket.pk}?type=apply_asset')
        self.assertNotIn('summary', submitted.data['ticket'])
        self.assertEqual(self.call().data, submitted.data)
        self.assertEqual(self.call(self.payload).data, submitted.data)
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertFalse(AssetPermission.objects.filter(from_ticket=True).exists())
        ticket.approve(self.alice)
        grant = AssetPermission.objects.get(pk=ticket.pk)
        self.assertEqual(grant.accounts, ['ops'])
        self.assertEqual(grant.protocols, ['ssh'])
        self.assertEqual(grant.actions, ActionChoices.connect | ActionChoices.share)
        self.assertEqual(grant.date_expired - grant.date_start, timedelta(hours=2))
        self.assertEqual(grant.date_start, datetime.fromisoformat(submitted.data['ticket']['date_start']))
        self.assertEqual(grant.date_expired, datetime.fromisoformat(submitted.data['ticket']['date_expired']))
        self.assertEqual(list(grant.users.all()), [self.applicant])
        self.assertEqual(list(grant.assets.all()), [self.asset])
        result = self.call(ticket_id=ticket.pk).data
        self.assertEqual(result['state'], 'approved')
        self.assertTrue(result['can_connect'])
        self.assertEqual(result['ticket']['protocol'], 'ssh')
        self.assertNotIn('reapply', result['ticket'])
        grant.is_active = False
        grant.save()
        self.assertFalse(self.call(ticket_id=ticket.pk).data['can_connect'])

    def test_multiple_protocols_share_one_ticket_and_grant(self) -> None:
        Protocol.objects.create(asset=self.asset, name='sftp', port=22)
        self.assertIn('sftp', self.call().data['protocols'])
        payload = {**self.payload, 'protocols': ['ssh', 'sftp', 'ssh']}
        del payload['protocol']
        response = self.call(payload)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.call(payload).data, response.data)
        self.assertEqual(self.call({**payload, 'protocols': ['all']}).status_code, 400)
        ticket = Ticket.objects.get()
        self.assertEqual(ticket.request_data['apply_protocols'], ['ssh', 'sftp'])
        self.assertEqual(response.data['ticket']['protocols'], ['ssh', 'sftp'])
        self.assertEqual(response.data['ticket']['protocol'], 'ssh')
        items = get_ticket_plugin(ticket.type).request_items(ticket)
        methods = next(item['value'] for item in items if item['name'] == 'apply_protocols')
        self.assertEqual(len(methods), 2)
        self.assertEqual(methods[1], 'SFTP')
        ticket.approve(self.alice)
        grant = AssetPermission.objects.get(from_ticket=True)
        self.assertEqual(grant.protocols, ['ssh', 'sftp'])
        self.assertEqual(grant.actions, ActionChoices.connect | ActionChoices.share)
        result = self.call(ticket_id=ticket.pk).data
        self.assertTrue(result['can_connect'])
        self.assertEqual(result['ticket']['protocol'], 'ssh')
        self.assertEqual(result['ticket']['protocols'], ['ssh', 'sftp'])

        exclusion = AssetPermission.objects.create(
            name='Exclude SSH', accounts=['!ops'], actions=ActionChoices.connect, protocols=['ssh'],
        )
        exclusion.assets.add(self.asset)
        exclusion.users.add(self.applicant)
        result = self.call(ticket_id=ticket.pk).data
        self.assertTrue(result['can_connect'])
        self.assertEqual(result['ticket']['protocol'], 'sftp')

    def test_approved_protocols_do_not_include_unrelated_grants(self) -> None:
        response = self.call({**self.payload, 'protocols': ['ssh', 'rdp']})
        self.assertEqual(response.status_code, 200, response.data)
        ticket = Ticket.objects.get()
        ticket.approve(self.alice)
        grant = AssetPermission.objects.get(pk=ticket.pk)
        grant.protocols = ['rdp']
        grant.save()
        other = AssetPermission.objects.create(
            name='Independent access', accounts=['ops'], actions=ActionChoices.connect, protocols=['ssh', 'rdp'],
        )
        other.assets.add(self.asset)
        other.users.add(self.applicant)
        result = self.call(ticket_id=ticket.pk).data
        self.assertTrue(result['can_connect'])
        self.assertEqual(result['ticket']['protocols'], ['rdp'])
        self.assertEqual(result['ticket']['protocol'], 'rdp')
        grant.actions = ActionChoices.share
        grant.save()
        self.assertFalse(self.call(ticket_id=ticket.pk).data['can_connect'])

    def approve_adjusted_request(self, accounts: list[str], actions: list[str]) -> Ticket:
        self.grant_query()
        Protocol.objects.create(asset=self.asset, name='sftp', port=22)
        response = self.call({**self.payload, 'protocols': ['ssh', 'sftp']})
        self.assertEqual(response.status_code, 200, response.data)
        ticket = Ticket.objects.get(pk=response.data['ticket']['id'])
        task = ticket.pending_task(self.alice)
        resources = {
            'apply_assets': [str(self.asset.pk)], 'apply_accounts': accounts, 'apply_actions': actions,
            'apply_date_start': ticket.request_data['apply_date_start'],
            'apply_date_expired': ticket.request_data['apply_date_expired'],
        }
        self.engine.adjust_resources(task, self.alice, resources, 'Adjust scope', expected_revision=0)
        self.engine.approve(task, self.alice, expected_revision=1)
        return ticket

    def test_approved_transfer_only_uses_sftp_and_respects_action_exclusions(self) -> None:
        ticket = self.approve_adjusted_request(['ops'], ['upload'])
        other = AssetPermission.objects.create(
            name='Independent access', accounts=['ops', 'audit'], protocols=['ssh', 'sftp'],
            actions=ActionChoices.connect | ActionChoices.upload,
        )
        other.assets.add(self.asset)
        other.users.add(self.applicant)
        result = self.call(ticket_id=ticket.pk).data
        self.assertTrue(result['can_connect'])
        self.assertEqual(result['ticket']['protocol'], 'sftp')

        exclusion = AssetPermission.objects.create(
            name='Exclude upload', accounts=['!ops'], protocols=['sftp'], actions=ActionChoices.upload,
        )
        exclusion.assets.add(self.asset)
        exclusion.users.add(self.applicant)
        self.assertFalse(self.call(ticket_id=ticket.pk).data['can_connect'])

    def test_approved_dynamic_user_with_and_without_a_matching_account(self) -> None:
        ticket = self.approve_adjusted_request(['@SPEC', '@USER'], ['connect'])
        for hosted in (False, True):
            with self.subTest(hosted=hosted):
                if hosted:
                    Account.objects.create(asset=self.asset, name='same-user', username=self.applicant.username)
                result = self.call(ticket_id=ticket.pk).data
                self.assertTrue(result['can_connect'])
                self.assertEqual(result['ticket']['protocol'], 'ssh')
        AssetPermission.objects.filter(pk=ticket.pk).update(date_expired=timezone.now() - timedelta(seconds=1))
        self.assertFalse(self.call(ticket_id=ticket.pk).data['can_connect'])

    def test_invalid_protocol_lists_are_not_partially_granted(self) -> None:
        payload = self.payload.copy()
        del payload['protocol']
        for fields in (
            {}, {'protocols': []}, {'protocols': 'ssh'}, {'protocols': ['']}, {'protocols': ['all']},
            {'protocols': ['ssh', 'all']}, {'protocols': ['ssh', 'unknown']}, {'protocols': ['ssh', 'sftp']},
            {'protocols': ['rdp', 'ssh'], 'protocol': 'ssh'}, {'protocols': [], 'protocol': 'ssh'},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.call({**payload, **fields}).status_code, 400)
        self.assertFalse(Ticket.objects.exists())

    def test_license_and_ticket_switch_required_before_read_or_submission(self) -> None:
        for disabled in ({'XPACK_LICENSE_IS_VALID': False}, {'TICKETS_ENABLED': False}):
            with self.subTest(disabled=disabled), self.settings(**disabled):
                for payload in (None, {}, self.payload):
                    response = self.call(payload)
                    self.assertEqual(response.status_code, 403)
                    self.assertNotIn(self.asset.name, str(response.data))
                self.assertFalse(Ticket.objects.exists())

    def test_disabled_feature_blocks_existing_ticket_without_changing_it(self) -> None:
        submitted = self.call(self.payload).data
        ticket_id = submitted['ticket']['id']
        for disabled in ({'XPACK_LICENSE_IS_VALID': False}, {'TICKETS_ENABLED': False}):
            with self.subTest(disabled=disabled), self.settings(**disabled):
                for response in (self.call(), self.call(ticket_id=ticket_id), self.call(self.payload)):
                    self.assertEqual(response.status_code, 403)
                    self.assertNotIn('ticket', response.data)
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertEqual(self.call(ticket_id=ticket_id).data, submitted)

    def test_progress_is_private_rejection_allows_resubmission(self) -> None:
        original = {**self.payload, 'duration': 24}
        submitted = self.call(original)
        self.assertEqual(submitted.status_code, 200, submitted.data)
        ticket = Ticket.objects.get()
        self.assertEqual(self.call(user=self.alice, ticket_id=ticket.pk).status_code, 404)
        self.assertEqual(self.call(user=self.alice).data['state'], 'ready')
        ticket.reject(self.alice, comment='No change window')
        response = self.call(ticket_id=ticket.pk)
        self.assertEqual(response.data['ticket']['reason'], 'No change window')
        self.assertEqual(response.data['ticket']['reapply'], {**original, 'protocols': ['ssh']})
        self.assertEqual(self.call(user=self.alice, ticket_id=ticket.pk).status_code, 404)
        self.assertEqual(response.data['state'], 'rejected')
        self.assertEqual(self.call().data['state'], 'ready')
        changed = {**self.payload, 'accounts': ['audit', 'ops'], 'unit': 'day'}
        again = self.call(changed)
        self.assertNotEqual(again.data['ticket']['id'], str(ticket.pk))
        self.assertFalse(AssetPermission.objects.filter(from_ticket=True).exists())
        latest = Ticket.objects.get(pk=again.data['ticket']['id'])
        latest.close(user=self.applicant)
        closed = self.call(ticket_id=latest.pk).data
        self.assertEqual(closed['state'], 'closed')
        self.assertEqual(closed['ticket']['reapply'], {**changed, 'protocols': ['ssh']})
        self.assertEqual(self.call().data['state'], 'ready')

    def test_failed_ticket_without_saved_unit_uses_requested_period(self) -> None:
        self.call(self.payload)
        ticket = Ticket.objects.get()
        Ticket.objects.filter(pk=ticket.pk).update(state='error', meta={'connection_asset': str(self.asset.pk)})
        result = self.call(ticket_id=ticket.pk).data
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(result['ticket']['reapply'], {**self.payload, 'protocols': ['ssh']})

    def test_adjustment_changes_status_but_not_the_original_application(self) -> None:
        self.grant_query()
        payload = {**self.payload, 'protocols': ['ssh', 'rdp']}
        now = timezone.now()
        resources = {
            'apply_assets': [str(self.asset.pk)], 'apply_accounts': ['audit'],
            'apply_actions': ['connect'], 'apply_date_start': now.isoformat(),
            'apply_date_expired': (now + timedelta(minutes=30)).isoformat(),
        }
        for approve in (False, True):
            with self.subTest(approve=approve):
                submitted = self.call(payload)
                ticket = Ticket.objects.get(pk=submitted.data['ticket']['id'])
                task = ticket.pending_task(self.alice)
                self.engine.adjust_resources(task, self.alice, resources, 'Restrict to audit', expected_revision=0)
                if approve:
                    self.engine.approve(task, self.alice, expected_revision=1)
                else:
                    ticket.reject(self.alice)
                result = self.call(ticket_id=ticket.pk).data
                self.assertEqual(result['ticket']['accounts'], ['audit'])
                self.assertEqual(result['ticket']['protocols'], ['ssh', 'rdp'])
                self.assertEqual(datetime.fromisoformat(result['ticket']['date_expired']), now + timedelta(minutes=30))
                if approve:
                    self.assertTrue(result['can_connect'])
                    self.assertEqual(AssetPermission.objects.get(pk=ticket.pk).actions, ActionChoices.connect)
                else:
                    self.assertEqual(result['ticket']['reapply'], payload)

    @override_settings(SECURITY_SESSION_SHARE=False)
    def test_resume_keeps_selected_protocol_and_granted_scope(self) -> None:
        submitted = self.call({**self.payload, 'protocol': 'rdp', 'accounts': ['ops', 'audit']})
        self.assertEqual(submitted.status_code, 200, submitted.data)
        ticket = Ticket.objects.get()
        self.assertEqual(self.call().data['ticket']['protocol'], 'rdp')
        ticket.approve(self.alice)
        result = self.call(ticket_id=ticket.pk).data
        self.assertEqual(result['ticket']['protocol'], 'rdp')
        self.assertTrue(result['can_connect'])
        grant = AssetPermission.objects.get(pk=ticket.pk)
        self.assertEqual(grant.actions, ActionChoices.connect | ActionChoices.share)
        self.assertCountEqual(grant.accounts, ['ops', 'audit'])
        self.assertCountEqual(result['ticket']['accounts'], grant.accounts)

    def test_no_disclosure_without_membership_or_ticket_access(self) -> None:
        for user in (self.outsider, self.bob):
            for payload in (None, self.payload):
                response = self.call(payload, user=user)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn(self.asset.name, str(response.data))
        self.assertEqual(self.call(org_id=self.other_org.pk).status_code, 404)
        self.asset.is_active = False
        self.asset.save()
        self.assertEqual(self.call(self.payload).status_code, 404)
        self.assertFalse(Ticket.objects.exists())

    @override_settings(TICKET_APPLY_ASSET_SCOPE='permed_valid')
    def test_view_only_and_expired_scope_checked_again_at_submission(self) -> None:
        self.assertEqual(self.call().status_code, 404)
        with self.settings(TICKET_APPLY_ASSET_SCOPE='permed'):
            self.assertEqual(self.call(self.payload).status_code, 404)
        grant = AssetPermission.objects.create(
            name='View', accounts=['ops'], actions=0, protocols=['ssh'],
            date_start=timezone.now() - timedelta(days=2), date_expired=timezone.now() + timedelta(days=1),
        )
        grant.assets.add(self.asset)
        grant.users.add(self.applicant)
        self.assertEqual(self.call().data['state'], 'ready')
        grant.date_expired = timezone.now() - timedelta(days=1)
        grant.save()
        self.assertEqual(self.call(self.payload).status_code, 404)
        with self.settings(TICKET_APPLY_ASSET_SCOPE='permed'):
            self.assertEqual(self.call(self.payload).data['state'], 'pending')

    def test_fixed_scope_and_stale_options(self) -> None:
        for changes in (
            {'accounts': []}, {'accounts': ['disabled']}, {'accounts': ['missing']},
            {'accounts': ['@ALL']}, {'accounts': ['ops', '!root']}, {'protocol': 'all'},
            {'protocol': 'ftp'}, {'workflow_id': str(uuid4())}, {'duration': 0},
            {'unit': 'month'}, {'apply_actions': ['upload']}, {'applicant': str(self.alice.pk)},
            {'apply_assets': [str(uuid4())]}, {'apply_users': [str(self.alice.pk)]},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.call({**self.payload, **changes}).status_code, 400)
        self.account.is_active = False
        self.account.save()
        self.assertEqual(self.call(self.payload).status_code, 400)
        self.assertFalse(Ticket.objects.exists())


@skipUnlessDBFeature('has_select_for_update')
@override_settings(XPACK_LICENSE_IS_VALID=True, TICKETS_ENABLED=True)
class ConnectionRequestConcurrencyTests(TransactionTestCase):
    role: Role
    asset: Asset
    race = test_workflow_concurrency.WorkflowConcurrencyTests.race
    workflow = test_plugins.TicketPluginTests.workflow
    call = ConnectionRequestTests.call
    setup_users = test_plugins.TicketPluginTests.__dict__['setUpTestData']
    setup_assets = test_plugins.TicketPluginFixture.setUp

    @patch('tickets.workflow.business.deliver_event')
    def test_two_tabs_share_one_pending_request(self, _delivery: Mock) -> None:
        self.setup_users()
        self.setup_assets()
        self.role.permissions.add(Permission.objects.get(content_type__app_label='tickets', codename='view_ticket'))
        Protocol.objects.create(asset=self.asset, name='ssh', port=22)
        Account.objects.create(asset=self.asset, name='ops', username='ops')
        payload = {'workflow_id': str(self.workflow().pk), 'accounts': ['ops'], 'protocol': 'ssh',
                   'duration': 1, 'unit': 'hour'}
        results = self.race([lambda: self.call(payload).data['ticket']['id'] for _ in range(2)])
        self.assertEqual(results, [str(Ticket.objects.get().pk)] * 2)
