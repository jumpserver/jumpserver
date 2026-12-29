from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from accounts.models import Account
from assets.models import Asset, Node, Platform, Protocol
from workspaces.const import WorkspaceAssetAction, WorkspaceAssetApproveType, WorkspaceAssetRequestStatus, WorkspaceRole
from workspaces.models import (
    WorkspaceAssetAutoApprovalRule, WorkspaceAssetGrant, WorkspaceAssetRequest, WorkspaceMember,
)
from workspaces.tests.test_workspace import WorkspaceTestCase
from workspaces.asset_requests import approve_request, check_request_within_permissions, submit_request
from orgs.models import Organization
from perms.const import ActionChoices
from perms.models import AssetPermission
from users.models import User


class WorkspaceAssetTestCase(WorkspaceTestCase):
    def setUp(self) -> None:
        super().setUp()
        push = patch('accounts.signal_handlers.push_accounts_if_need.delay')
        push.start()
        self.addCleanup(push.stop)
        # Bob maintains the team workspace and requests assets.
        WorkspaceMember.objects.filter(workspace=self.team, user=self.bob).update(role=WorkspaceRole.maintainer)
        self.platform = Platform.objects.create(name='Workspace pool Linux')
        self.web = self.create_asset('pool-web')
        self.db = self.create_asset('pool-db')
        self.secret = self.create_asset('pool-secret')
        self.permit(self.bob, [self.web, self.db], ['ops'])

    def create_asset(self, name: str) -> Asset:
        asset = Asset.objects.create(name=name, address='192.0.2.10', platform=self.platform)
        Protocol.objects.create(asset=asset, name='ssh', port=22)
        for username in ('ops', 'root'):
            Account.objects.create(asset=asset, name=username, username=username, secret='s3cret')
        return asset

    def permit(self, user: User, assets: list[Asset], accounts: list[str],
               actions: int = ActionChoices.connect) -> AssetPermission:
        perm = AssetPermission.objects.create(
            name=str(uuid4()), accounts=accounts, actions=actions, protocols=['all'],
            date_start=timezone.now() - timedelta(minutes=1), date_expired=timezone.now() + timedelta(days=1),
        )
        perm.assets.add(*assets)
        perm.users.add(user)
        return perm

    def make_request(self, assets: list[Asset], accounts: list[str] | None = None,
                     actions: int = WorkspaceAssetAction.execute, **kwargs) -> WorkspaceAssetRequest:
        request = WorkspaceAssetRequest.objects.create(
            workspace=self.team, applicant=self.bob, applicant_display=str(self.bob),
            accounts=accounts or ['ops'], actions=actions, **kwargs,
        )
        request.assets.set(assets)
        return request

    def make_rule(self, **kwargs) -> WorkspaceAssetAutoApprovalRule:
        data = {
            'name': str(uuid4()), 'users': {'type': 'all'}, 'assets': {'type': 'all'},
            'accounts': ['ops'], 'actions': WorkspaceAssetAction.execute,
        }
        data.update(kwargs)
        return WorkspaceAssetAutoApprovalRule.objects.create(**data)


class RequestPermissionTests(WorkspaceAssetTestCase):
    def test_permitted_assets_and_accounts_can_be_requested(self) -> None:
        check_request_within_permissions(self.bob, [self.web, self.db], ['ops'], WorkspaceAssetAction.execute)

    def test_unpermitted_account_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            check_request_within_permissions(self.bob, [self.web], ['root'], WorkspaceAssetAction.execute)

    def test_unpermitted_asset_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            check_request_within_permissions(self.bob, [self.secret], ['ops'], WorkspaceAssetAction.execute)

    def test_upload_needs_upload_permission(self) -> None:
        with self.assertRaises(ValidationError):
            check_request_within_permissions(self.bob, [self.web], ['ops'], WorkspaceAssetAction.upload)

        self.permit(self.bob, [self.web], ['ops'], actions=ActionChoices.upload)
        check_request_within_permissions(self.bob, [self.web], ['ops'], WorkspaceAssetAction.all())

    def test_all_accounts_cannot_be_requested(self) -> None:
        self.permit(self.bob, [self.web], ['@ALL'])

        with self.assertRaises(ValidationError):
            check_request_within_permissions(self.bob, [self.web], ['@ALL'], WorkspaceAssetAction.execute)


class AutoApprovalTests(WorkspaceAssetTestCase):
    def test_without_rule_request_stays_pending(self) -> None:
        request = submit_request(self.make_request([self.web]))

        request.refresh_from_db()
        self.assertEqual(request.status, WorkspaceAssetRequestStatus.pending)
        self.assertFalse(WorkspaceAssetGrant.objects.exists())

    def test_matching_rule_approves_and_clamps_validity(self) -> None:
        rule = self.make_rule(max_days=30)

        request = submit_request(self.make_request([self.web, self.db]))

        request.refresh_from_db()
        self.assertEqual(request.status, WorkspaceAssetRequestStatus.approved)
        self.assertEqual(request.processed_rule, rule)
        grants = WorkspaceAssetGrant.objects.filter(request=request)
        self.assertEqual({g.asset_id for g in grants}, {self.web.id, self.db.id})
        for grant in grants:
            self.assertEqual(grant.approve_type, WorkspaceAssetApproveType.auto)
            self.assertEqual(grant.approved_rule, rule)
            self.assertLessEqual(grant.date_expired, timezone.now() + timedelta(days=30))

    def test_rule_must_cover_every_asset(self) -> None:
        self.make_rule(assets={'type': 'ids', 'ids': [str(self.web.id)]})

        request = submit_request(self.make_request([self.web, self.db]))

        self.assertEqual(request.status, WorkspaceAssetRequestStatus.pending)

    def test_rule_must_cover_accounts_actions_users_and_workspace(self) -> None:
        cases = [
            {'accounts': ['deploy']},
            {'actions': WorkspaceAssetAction.upload},
            {'users': {'type': 'ids', 'ids': [str(self.carol.id)]}},
        ]
        for kwargs in cases:
            with self.subTest(**kwargs):
                rule = self.make_rule(**kwargs)
                request = submit_request(self.make_request([self.web]))
                self.assertEqual(request.status, WorkspaceAssetRequestStatus.pending)
                rule.delete()

        rule = self.make_rule()
        other = self.team.__class__.objects.create(name='Other', type='team', org_id=self.org.id)
        rule.workspaces.add(other)
        request = submit_request(self.make_request([self.web]))
        self.assertEqual(request.status, WorkspaceAssetRequestStatus.pending)

    def test_inactive_rule_is_ignored(self) -> None:
        self.make_rule(is_active=False)

        request = submit_request(self.make_request([self.web]))

        self.assertEqual(request.status, WorkspaceAssetRequestStatus.pending)

    def test_request_is_processed_once(self) -> None:
        request = self.make_request([self.web])
        approve_request(request, user=self.admin)

        with self.assertRaises(ValidationError):
            approve_request(request, user=self.admin)


class GrantValidityTests(WorkspaceAssetTestCase):
    def test_expired_and_inactive_grants_are_not_valid(self) -> None:
        common = {'workspace': self.team, 'accounts': ['ops']}
        valid = WorkspaceAssetGrant.objects.create(asset=self.web, **common)
        WorkspaceAssetGrant.objects.create(asset=self.db, is_active=False, **common)
        WorkspaceAssetGrant.objects.create(
            asset=self.secret, date_expired=timezone.now() - timedelta(minutes=1), **common,
        )

        self.assertEqual(list(WorkspaceAssetGrant.objects.valid()), [valid])

    def test_grant_survives_applicant_permission_changes(self) -> None:
        request = self.make_request([self.web])
        approve_request(request, user=self.admin)

        AssetPermission.objects.all().delete()

        self.assertTrue(WorkspaceAssetGrant.objects.valid().filter(asset=self.web).exists())

    def test_grant_saves_in_workspace_org(self) -> None:
        grant = WorkspaceAssetGrant.objects.create(workspace=self.team, asset=self.web, accounts=['ops'])

        self.assertEqual(str(grant.org_id), str(self.org.id))


@override_settings(WORKSPACE_ASSET_APPROVAL_ENABLED=True)
class WorkspaceAssetRequestApiTests(WorkspaceAssetTestCase):
    url = '/api/v1/workspaces/asset-requests/'

    def post_request(self, assets: list[Asset], accounts: list[str] | None = None, **data):
        payload = {
            'workspace': str(self.team.id), 'assets': [str(a.id) for a in assets],
            'accounts': accounts or ['ops'], 'actions': ['execute'],
        }
        payload.update(data)
        return self.client.post(self.url, payload, format='json')

    def test_maintainer_submits_pending_request(self) -> None:
        self.login(self.bob)

        response = self.post_request([self.web])

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['status']['value'], WorkspaceAssetRequestStatus.pending)

    def test_auto_approved_request_is_returned_as_approved(self) -> None:
        self.make_rule()
        self.login(self.bob)

        response = self.post_request([self.web])

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['status']['value'], WorkspaceAssetRequestStatus.approved)

    def test_operator_cannot_request(self) -> None:
        WorkspaceMember.objects.create(workspace=self.team, user=self.carol, role=WorkspaceRole.operator)
        self.permit(self.carol, [self.web], ['ops'])
        self.login(self.carol)

        response = self.post_request([self.web])

        self.assertEqual(response.status_code, 403, response.content)

    def test_request_outside_own_permissions_is_rejected(self) -> None:
        self.login(self.bob)

        response = self.post_request([self.secret])

        self.assertEqual(response.status_code, 400, response.content)

    def test_admin_approves_and_rejects(self) -> None:
        pending = [self.make_request([self.web]), self.make_request([self.db])]
        self.login(self.admin, 'workspaces.approve_workspaceassetrequest')

        response = self.client.post(f'{self.url}{pending[0].id}/approve/', {'comment': 'ok'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(WorkspaceAssetGrant.objects.filter(asset=self.web, approved_by=self.admin).exists())

        response = self.client.post(f'{self.url}{pending[1].id}/reject/', {'comment': 'no'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['status']['value'], WorkspaceAssetRequestStatus.rejected)
        self.assertFalse(WorkspaceAssetGrant.objects.filter(asset=self.db).exists())

    def test_approve_requires_permission(self) -> None:
        request = self.make_request([self.web])
        self.login(self.alice)

        response = self.client.post(f'{self.url}{request.id}/approve/', {}, format='json')

        self.assertEqual(response.status_code, 403, response.content)

    def test_only_applicant_cancels(self) -> None:
        request = self.make_request([self.web])
        self.login(self.alice)
        self.assertEqual(self.client.post(f'{self.url}{request.id}/cancel/').status_code, 400)

        self.login(self.bob)
        response = self.client.post(f'{self.url}{request.id}/cancel/')

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['status']['value'], WorkspaceAssetRequestStatus.canceled)

    def test_approver_lists_requests_to_approve(self) -> None:
        # Carol approves the workspace but is not a member.
        self.team.asset_approvers.add(self.carol)
        pending = self.make_request([self.web])
        processed = self.make_request([self.db], status=WorkspaceAssetRequestStatus.rejected)
        self.login(self.carol)

        response = self.client.get(self.url)
        self.assertEqual({r['id']: r['can_approve'] for r in response.json()}, {
            str(pending.id): True, str(processed.id): False,
        })

        response = self.client.get(self.url, {'approvable': '1'})
        self.assertEqual([r['id'] for r in response.json()], [str(pending.id)])

    def test_applicant_cannot_approve_own_request(self) -> None:
        self.make_request([self.web])
        self.login(self.bob)

        response = self.client.get(self.url)
        self.assertEqual([r['can_approve'] for r in response.json()], [False])
        self.assertEqual(self.client.get(self.url, {'approvable': '1'}).json(), [])

    def test_admin_lists_every_pending_request(self) -> None:
        request = self.make_request([self.web])
        self.login(self.admin, 'workspaces.approve_workspaceassetrequest')

        response = self.client.get(self.url, {'approvable': '1'})

        self.assertEqual([(r['id'], r['can_approve']) for r in response.json()], [(str(request.id), True)])

    def test_outsider_does_not_see_requests(self) -> None:
        self.make_request([self.web])
        self.login(self.carol)

        response = self.client.get(self.url)

        self.assertEqual(response.json(), [])


class WorkspaceAssetGrantApiTests(WorkspaceAssetTestCase):
    def test_approval_routes_disabled_by_default(self) -> None:
        self.login(self.bob)
        for endpoint in ('asset-requests', 'auto-approval-rules'):
            url = f'/api/v1/workspaces/{endpoint}/'
            self.assertEqual(self.client.post(url, {}, format='json').status_code, 403)
            self.assertEqual(self.client.get(url).status_code, 403)

    url = '/api/v1/workspaces/asset-grants/'

    def setUp(self) -> None:
        super().setUp()
        self.grant = WorkspaceAssetGrant.objects.create(workspace=self.team, asset=self.web, accounts=['ops'])

    def test_members_see_pool_and_outsiders_do_not(self) -> None:
        self.login(self.bob)
        self.assertEqual([g['id'] for g in self.client.get(self.url).json()], [str(self.grant.id)])

        self.login(self.carol)
        self.assertEqual(self.client.get(self.url).json(), [])

    def test_grant_form_offers_execute_and_upload(self) -> None:
        self.login(self.admin, 'workspaces.add_workspaceassetgrant', 'workspaces.view_workspaceassetgrant')
        response = self.client.options(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        tree = response.json()['actions']['POST']['actions']['tree']
        self.assertEqual([choice['value'] for choice in tree[0]['children']], ['execute', 'upload'])

    def test_admin_adds_assets_and_nodes(self) -> None:
        node = Node.org_root()
        self.login(self.admin, 'workspaces.add_workspaceassetgrant')

        response = self.client.post(self.url, {
            'workspace': str(self.team.id), 'assets': [str(self.db.id)], 'nodes': [str(node.id)],
            'accounts': ['@ALL'], 'actions': ['execute', 'upload'],
        }, format='json')

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(response.json()), 2)
        node_grant = WorkspaceAssetGrant.objects.get(node=node)
        self.assertEqual(node_grant.actions, WorkspaceAssetAction.all())

    def test_members_cannot_add_grants_directly(self) -> None:
        self.login(self.alice)

        response = self.client.post(self.url, {
            'workspace': str(self.team.id), 'assets': [str(self.db.id)], 'accounts': ['ops'],
        }, format='json')

        self.assertEqual(response.status_code, 403, response.content)

    def test_admin_cannot_add_assets_of_other_org(self) -> None:
        self.login(self.admin, 'workspaces.add_workspaceassetgrant')
        self.client.credentials(HTTP_X_JMS_ORG=Organization.ROOT_ID)
        from orgs.utils import tmp_to_org
        with tmp_to_org(self.other_org):
            foreign = Asset.objects.create(name='foreign', address='192.0.2.20', platform=self.platform)

        response = self.client.post(self.url, {
            'workspace': str(self.team.id), 'assets': [str(foreign.id)], 'accounts': ['ops'],
        }, format='json')

        self.assertEqual(response.status_code, 400, response.content)

    def test_owner_removes_grant_but_maintainer_cannot(self) -> None:
        self.login(self.bob)
        self.assertEqual(self.client.delete(f'{self.url}{self.grant.id}/').status_code, 403)

        self.login(self.alice)
        self.assertEqual(self.client.delete(f'{self.url}{self.grant.id}/').status_code, 204)


@override_settings(WORKSPACE_ASSET_APPROVAL_ENABLED=True)
class AutoApprovalRuleApiTests(WorkspaceAssetTestCase):
    url = '/api/v1/workspaces/auto-approval-rules/'

    def test_requires_rbac_permission(self) -> None:
        self.login(self.alice)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_admin_creates_rule(self) -> None:
        self.login(self.admin, 'workspaces.add_workspaceassetautoapprovalrule')

        response = self.client.post(self.url, {
            'name': 'Web ops', 'users': {'type': 'all'}, 'assets': {'type': 'all'},
            'accounts': ['ops'], 'actions': ['execute'], 'max_days': 365,
            'workspaces': [str(self.team.id)],
        }, format='json')

        self.assertEqual(response.status_code, 201, response.content)


class OrgLeaveTests(WorkspaceAssetTestCase):
    def test_leaving_org_removes_team_memberships(self) -> None:
        self.bob.remove()

        self.assertFalse(WorkspaceMember.objects.filter(user=self.bob, workspace=self.team).exists())
        self.assertTrue(WorkspaceMember.objects.filter(user=self.alice, workspace=self.team).exists())


@override_settings(WORKSPACE_ASSET_APPROVAL_ENABLED=True)
class ApproverTests(WorkspaceAssetTestCase):
    requests_url = '/api/v1/workspaces/asset-requests/'

    def setUp(self) -> None:
        super().setUp()
        from rbac.builtin import BuiltinRole
        self.org.add_member(self.admin, role=BuiltinRole.org_admin.get_role())
        pending = patch('workspaces.asset_requests.WorkspaceAssetRequestPendingMsg')
        processed = patch('workspaces.asset_requests.WorkspaceAssetRequestProcessedMsg')
        self.pending_msg = pending.start()
        self.processed_msg = processed.start()
        self.addCleanup(pending.stop)
        self.addCleanup(processed.stop)

    def notified(self, msg_cls) -> set:
        return {call.args[0] for call in msg_cls.call_args_list}

    def test_org_admins_are_notified_by_default(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            submit_request(self.make_request([self.web]))

        self.assertIn(self.admin, self.notified(self.pending_msg))
        self.assertNotIn(self.alice, self.notified(self.pending_msg))

    def test_workspace_approvers_replace_admins(self) -> None:
        self.team.asset_approvers.add(self.carol)

        with self.captureOnCommitCallbacks(execute=True):
            submit_request(self.make_request([self.web]))

        self.assertEqual(self.notified(self.pending_msg), {self.carol})

    def test_auto_approval_notifies_applicant_only(self) -> None:
        self.make_rule()

        with self.captureOnCommitCallbacks(execute=True):
            submit_request(self.make_request([self.web]))

        self.assertEqual(self.notified(self.pending_msg), set())
        self.assertEqual(self.notified(self.processed_msg), {self.bob})

    def test_workspace_approver_approves_without_rbac_permission(self) -> None:
        self.team.asset_approvers.add(self.carol)
        request = self.make_request([self.web])
        self.login(self.carol)

        self.assertEqual(len(self.client.get(self.requests_url).json()), 1)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f'{self.requests_url}{request.id}/approve/', {}, format='json')

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.notified(self.processed_msg), {self.bob})

    def test_rejection_notifies_applicant(self) -> None:
        request = self.make_request([self.web])

        from workspaces.asset_requests import reject_request
        reject_request(request, self.admin, 'no')

        self.assertEqual(self.notified(self.processed_msg), {self.bob})

    def test_owner_cannot_choose_approvers(self) -> None:
        self.login(self.alice)

        response = self.client.patch(
            f'/api/v1/workspaces/my-workspaces/{self.team.id}/', {'asset_approvers': [str(self.alice.id)]}, format='json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(self.team.asset_approvers.exists())

    def test_admin_chooses_approvers(self) -> None:
        self.login(self.admin, 'workspaces.change_workspace')

        response = self.client.patch(
            f'/api/v1/workspaces/workspaces/{self.team.id}/', {'asset_approvers': [str(self.carol.id)]}, format='json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(list(self.team.asset_approvers.all()), [self.carol])

    def test_approvers_must_be_org_members(self) -> None:
        self.login(self.admin, 'workspaces.change_workspace')

        response = self.client.patch(
            f'/api/v1/workspaces/workspaces/{self.team.id}/', {'asset_approvers': [str(self.outsider.id)]}, format='json',
        )

        self.assertEqual(response.status_code, 400, response.content)


class MessageLinkTests(WorkspaceAssetTestCase):
    @override_settings(SITE_URL='https://jms.example.com')
    def test_pending_message_links_to_asset_approvals(self) -> None:
        from workspaces.notifications import WorkspaceAssetRequestPendingMsg

        request = self.make_request([self.web])
        html = WorkspaceAssetRequestPendingMsg(self.admin, request).get_html_msg()['message']
        self.assertIn(f'https://jms.example.com/ui/#/jobs/approvals?oid={self.org.id}', html)

    @override_settings(SITE_URL='')
    def test_messages_have_no_link_without_site_url(self) -> None:
        from workspaces.notifications import WorkspaceAssetRequestPendingMsg

        html = WorkspaceAssetRequestPendingMsg(self.admin, self.make_request([self.web])).get_html_msg()['message']
        self.assertNotIn('<a ', html)
