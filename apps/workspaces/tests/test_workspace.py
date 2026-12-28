from unittest.mock import patch

from django.test import override_settings
from rest_framework.test import APITestCase

from rest_framework import serializers

from workspaces import features
from workspaces.const import WorkspaceAction, WorkspaceRole, WorkspaceType
from workspaces.features import get_workspace_setting, register_workspace_feature
from workspaces.models import Workspace, WorkspaceMember
from workspaces.utils import get_workspace_role, has_workspace_perm
from orgs.models import Organization
from orgs.utils import tmp_to_org
from users.models import User, UserGroup


@override_settings(MIDDLEWARE=['orgs.middleware.OrgMiddleware'])
class WorkspaceTestCase(APITestCase):
    def setUp(self) -> None:
        self.addCleanup(Organization.expire_orgs_mapping)
        self.org = Organization.default()
        self.other_org, = Organization.objects.bulk_create([Organization(name='Workspace other org')])
        self.enterContext(tmp_to_org(self.org))

        # Grant RBAC permissions per username without touching role bindings.
        self.user_perms: dict[str, list[str]] = {}
        user_perms = self.user_perms
        self.enterContext(patch.object(User, 'perms', property(lambda u: user_perms.get(u.username, []))))

        self.alice = self.create_user('ws-alice')
        self.bob = self.create_user('ws-bob')
        self.carol = self.create_user('ws-carol')
        self.outsider = self.create_user('ws-outsider', org=self.other_org)
        self.admin = self.create_user('ws-admin')

        self.team = Workspace.objects.create(name='SRE', type=WorkspaceType.team, org_id=self.org.id)
        WorkspaceMember.objects.create(workspace=self.team, user=self.alice, role=WorkspaceRole.owner)
        WorkspaceMember.objects.create(workspace=self.team, user=self.bob, role=WorkspaceRole.operator)
        self.client.credentials(HTTP_X_JMS_ORG=str(self.org.id))

    def create_user(self, username: str, org: Organization | None = None) -> User:
        user = User.objects.create(username=username, name=username, email=f'{username}@example.com')
        (org or self.org).add_member(user)
        return user

    def login(self, user: User, *perms: str) -> None:
        self.user_perms[user.username] = list(perms)
        self.client.force_authenticate(user)


class WorkspaceModelTests(WorkspaceTestCase):
    def test_personal_workspace_is_unique_and_orgless(self) -> None:
        first = Workspace.objects.get_or_create_personal(self.alice)
        second = Workspace.objects.get_or_create_personal(self.alice)

        self.assertEqual(first.id, second.id)
        self.assertTrue(first.is_personal)
        self.assertEqual(first.org_id, '')

    def test_team_workspace_requires_real_org(self) -> None:
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            Workspace.objects.create(name='Root', type=WorkspaceType.team, org_id=Organization.ROOT_ID)

    def test_role_comes_from_highest_membership(self) -> None:
        group = UserGroup.objects.create(name='ws-group')
        self.bob.groups.add(group)
        WorkspaceMember.objects.create(workspace=self.team, user_group=group, role=WorkspaceRole.maintainer)

        self.assertEqual(get_workspace_role(self.team, self.bob), WorkspaceRole.maintainer)
        self.assertEqual(get_workspace_role(self.team, self.alice), WorkspaceRole.owner)
        self.assertIsNone(get_workspace_role(self.team, self.carol))

    def test_inactive_workspace_grants_nothing(self) -> None:
        self.team.is_active = False
        self.team.save()

        self.assertIsNone(get_workspace_role(self.team, self.alice))

    def test_role_actions(self) -> None:
        self.assertTrue(has_workspace_perm(self.team, self.bob, WorkspaceAction.run))
        self.assertFalse(has_workspace_perm(self.team, self.bob, WorkspaceAction.edit))
        self.assertTrue(has_workspace_perm(self.team, self.alice, WorkspaceAction.manage))

    def test_personal_workspace_is_private(self) -> None:
        personal = Workspace.objects.get_or_create_personal(self.alice)
        self.user_perms[self.admin.username] = ['workspaces.view_workspace', 'workspaces.change_workspace']

        self.assertTrue(has_workspace_perm(personal, self.alice, WorkspaceAction.manage))
        self.assertFalse(has_workspace_perm(personal, self.admin, WorkspaceAction.view))

    def test_org_admin_override_is_limited_to_view_and_manage(self) -> None:
        self.user_perms[self.admin.username] = ['workspaces.view_workspace', 'workspaces.change_workspace']

        self.assertTrue(has_workspace_perm(self.team, self.admin, WorkspaceAction.view))
        self.assertTrue(has_workspace_perm(self.team, self.admin, WorkspaceAction.manage))
        self.assertFalse(has_workspace_perm(self.team, self.admin, WorkspaceAction.run))

    def test_org_admin_override_stays_in_current_org(self) -> None:
        foreign = Workspace.objects.create(name='Foreign', type=WorkspaceType.team, org_id=self.other_org.id)
        self.user_perms[self.admin.username] = ['workspaces.view_workspace']

        self.assertFalse(has_workspace_perm(foreign, self.admin, WorkspaceAction.view))

    def test_org_delete_removes_team_workspaces(self) -> None:
        org = Organization.objects.create(name='Workspace temp org')
        Workspace.objects.create(name='Temp', type=WorkspaceType.team, org_id=org.id)

        org.delete()

        self.assertFalse(Workspace.objects.filter(org_id=org.id).exists())


class MyWorkspaceApiTests(WorkspaceTestCase):
    url = '/api/v1/workspaces/my-workspaces/'

    def test_list_contains_personal_and_joined_team_only(self) -> None:
        Workspace.objects.create(name='DBA', type=WorkspaceType.team, org_id=self.org.id)
        self.login(self.bob)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200, response.content)
        names = sorted((w['type']['value'], w['name']) for w in response.json())
        self.assertEqual(names, [('personal', 'ws-bob'), ('team', 'SRE')])
        team = next(w for w in response.json() if w['name'] == 'SRE')
        self.assertEqual(team['my_role']['value'], WorkspaceRole.operator)

    def test_create_requires_permission_and_makes_creator_owner(self) -> None:
        self.login(self.carol)
        response = self.client.post(self.url, {'name': 'Web'}, format='json')
        self.assertEqual(response.status_code, 403, response.content)

        self.login(self.carol, 'workspaces.add_workspace')
        response = self.client.post(self.url, {'name': 'Web'}, format='json')

        self.assertEqual(response.status_code, 201, response.content)
        workspace = Workspace.objects.get(id=response.json()['id'])
        self.assertEqual(workspace.org_id, str(self.org.id))
        self.assertEqual(get_workspace_role(workspace, self.carol), WorkspaceRole.owner)

    def test_slug_is_stable_and_unique_within_the_organization(self) -> None:
        self.login(self.carol, 'workspaces.add_workspace')
        for slug in ('personal', 'UPPER', 'invalid_slug', 'a--b', 'sre'):
            response = self.client.post(self.url, {'name': 'Web', 'slug': slug}, format='json')
            self.assertEqual(response.status_code, 400, response.content)
        response = self.client.post(self.url, {'name': 'Web', 'slug': 'prod-ops'}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['slug'], 'prod-ops')
        url = f"{self.url}{response.json()['id']}/"
        self.assertEqual(self.client.patch(url, {'slug': 'other'}, format='json').status_code, 400)
        self.assertEqual(self.client.patch(url, {'name': 'Web 2'}, format='json').json()['slug'], 'prod-ops')
        other = Workspace.objects.create(org_id=self.other_org.id, name='Other', slug='prod-ops')
        self.assertEqual(other.slug, 'prod-ops')

    def test_slug_lookup_respects_visibility_and_organization(self) -> None:
        url = f'{self.url}by-slug/sre/'
        self.login(self.bob)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['id'], str(self.team.pk))
        self.assertEqual(self.client.get(url, {'org_id': str(self.other_org.id)}).status_code, 404)
        self.login(self.carol)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login(self.admin, 'workspaces.view_workspace')
        self.assertEqual(self.client.get(url).status_code, 200)
        Workspace.objects.create(name='SRE', org_id=self.other_org.id)
        self.client.credentials(HTTP_X_JMS_ORG=Organization.ROOT_ID)
        self.assertEqual(self.client.get(url).status_code, 404)
        response = self.client.get(url, {'org_id': str(self.org.id)})
        self.assertEqual(response.json()['id'], str(self.team.id))

    def test_generated_slugs_for_existing_clients(self) -> None:
        self.assertEqual(self.team.slug, 'sre')
        for name in ('中文', 'Personal', 'SRE!', 'New Space'):
            team = Workspace.objects.create(name=name, org_id=self.org.id)
            self.assertTrue(team.slug and Workspace.valid_slug(team.slug))
            self.assertNotEqual(team.slug, self.team.slug)
        self.assertIsNone(Workspace.objects.get_or_create_personal(self.bob).slug)

    def test_create_rejects_duplicate_name_in_org(self) -> None:
        self.login(self.carol, 'workspaces.add_workspace')

        response = self.client.post(self.url, {'name': 'SRE'}, format='json')

        self.assertEqual(response.status_code, 400, response.content)

    def test_create_rejects_root_org(self) -> None:
        self.login(self.carol, 'workspaces.add_workspace')
        self.client.credentials(HTTP_X_JMS_ORG=Organization.ROOT_ID)

        response = self.client.post(self.url, {'name': 'Root'}, format='json')

        self.assertEqual(response.status_code, 400, response.content)

    def test_only_owner_can_update(self) -> None:
        detail = f'{self.url}{self.team.id}/'
        self.login(self.bob)
        self.assertEqual(self.client.patch(detail, {'comment': 'x'}, format='json').status_code, 403)

        self.login(self.alice)
        response = self.client.patch(detail, {'comment': 'x'}, format='json')

        self.assertEqual(response.status_code, 200, response.content)

    def test_owner_cannot_deactivate_workspace(self) -> None:
        self.login(self.alice)

        response = self.client.patch(f'{self.url}{self.team.id}/', {'is_active': False}, format='json')

        self.assertEqual(response.status_code, 200, response.content)
        self.team.refresh_from_db()
        self.assertTrue(self.team.is_active)

    def test_personal_workspace_cannot_be_deleted(self) -> None:
        personal = Workspace.objects.get_or_create_personal(self.alice)
        self.login(self.alice)

        response = self.client.delete(f'{self.url}{personal.id}/')

        self.assertEqual(response.status_code, 403, response.content)

    def test_non_member_cannot_open_team_workspace(self) -> None:
        self.login(self.carol)

        response = self.client.get(f'{self.url}{self.team.id}/')

        self.assertEqual(response.status_code, 404, response.content)

    def test_current_defaults_to_personal_and_honors_header(self) -> None:
        self.login(self.bob)
        response = self.client.get(f'{self.url}current/')
        self.assertEqual(response.json()['type']['value'], WorkspaceType.personal)

        response = self.client.get(f'{self.url}current/', HTTP_X_JMS_WORKSPACE=str(self.team.id))
        self.assertEqual(response.json()['id'], str(self.team.id))

    def test_list_reports_my_actions(self) -> None:
        self.login(self.bob)
        team = next(w for w in self.client.get(self.url).json() if w['name'] == 'SRE')
        self.assertEqual(sorted(team['my_actions']), ['run', 'view'])

    def test_features_add_settings_sections_and_capabilities(self) -> None:
        class DemoSettings(serializers.Serializer):
            enabled = serializers.BooleanField(default=False)

        def capabilities(workspace: Workspace, user: User) -> dict:
            return {'demo': bool(get_workspace_setting(workspace, 'demo', 'enabled')) and user == self.alice}

        self.team.settings = {'legacy': 1}
        self.team.save()
        with patch.dict(features._features, clear=True):
            register_workspace_feature('demo', settings_serializer=DemoSettings, capabilities=capabilities)
            self.login(self.alice)
            detail = f'{self.url}{self.team.id}/'

            response = self.client.patch(detail, {'settings': {'demo': {'enabled': True}}}, format='json')

            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['settings'], {'demo': {'enabled': True}})
            self.assertEqual(response.json()['capabilities'], {'demo': {'demo': True}})
            self.team.refresh_from_db()
            self.assertEqual(self.team.settings, {'legacy': 1, 'demo': {'enabled': True}})

    def test_owner_lists_member_candidates_of_the_org(self) -> None:
        group = UserGroup.objects.create(name='ws-ops-group', org_id=self.org.id)
        url = f'{self.url}{self.team.id}/member-candidates/'

        self.login(self.bob)
        self.assertEqual(self.client.get(url).status_code, 403)

        self.login(self.alice)
        response = self.client.get(url, {'search': 'ws-'})
        self.assertEqual(response.status_code, 200, response.content)
        usernames = {u['username'] for u in response.json()}
        self.assertIn('ws-carol', usernames)
        self.assertNotIn('ws-outsider', usernames)
        groups = self.client.get(url, {'type': 'user_group', 'search': 'ops-group'}).json()
        self.assertEqual(groups, [{'id': str(group.id), 'name': 'ws-ops-group'}])

    def test_current_hides_unjoined_workspace(self) -> None:
        self.login(self.carol)

        response = self.client.get(f'{self.url}current/', HTTP_X_JMS_WORKSPACE=str(self.team.id))

        self.assertEqual(response.status_code, 404, response.content)


class WorkspaceAdminApiTests(WorkspaceTestCase):
    url = '/api/v1/workspaces/workspaces/'

    def test_requires_rbac_permission(self) -> None:
        self.login(self.alice)

        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_lists_team_workspaces_of_current_org(self) -> None:
        Workspace.objects.create(name='Foreign', type=WorkspaceType.team, org_id=self.other_org.id)
        Workspace.objects.get_or_create_personal(self.alice)
        self.login(self.admin, 'workspaces.view_workspace')

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([w['name'] for w in response.json()], ['SRE'])

    def test_create_with_owners(self) -> None:
        self.login(self.admin, 'workspaces.add_workspace')

        response = self.client.post(self.url, {'name': 'NOC', 'owners': [str(self.carol.id)]}, format='json')

        self.assertEqual(response.status_code, 201, response.content)
        workspace = Workspace.objects.get(id=response.json()['id'])
        self.assertEqual(get_workspace_role(workspace, self.carol), WorkspaceRole.owner)
        self.assertIsNone(get_workspace_role(workspace, self.admin))
        self.assertEqual([o['id'] for o in response.json()['owners']], [str(self.carol.id)])

    def test_create_rejects_owner_outside_org(self) -> None:
        self.login(self.admin, 'workspaces.add_workspace')

        response = self.client.post(self.url, {'name': 'NOC', 'owners': [str(self.outsider.id)]}, format='json')

        self.assertEqual(response.status_code, 400, response.content)


class WorkspaceMemberApiTests(WorkspaceTestCase):
    url = '/api/v1/workspaces/members/'

    def member_of(self, user: User) -> WorkspaceMember:
        return WorkspaceMember.objects.get(workspace=self.team, user=user)

    def test_owner_adds_member(self) -> None:
        self.login(self.alice)

        response = self.client.post(self.url, {
            'workspace': str(self.team.id), 'user': str(self.carol.id), 'role': 'maintainer',
        }, format='json')

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(get_workspace_role(self.team, self.carol), WorkspaceRole.maintainer)

    def test_operator_cannot_add_member(self) -> None:
        self.login(self.bob)

        response = self.client.post(self.url, {
            'workspace': str(self.team.id), 'user': str(self.carol.id),
        }, format='json')

        self.assertEqual(response.status_code, 403, response.content)

    def test_rejects_user_outside_org(self) -> None:
        self.login(self.alice)

        response = self.client.post(self.url, {
            'workspace': str(self.team.id), 'user': str(self.outsider.id),
        }, format='json')

        self.assertEqual(response.status_code, 400, response.content)

    def test_rejects_user_group_of_other_org(self) -> None:
        with tmp_to_org(self.other_org):
            group = UserGroup.objects.create(name='foreign-group')
        self.login(self.alice)
        self.client.credentials(HTTP_X_JMS_ORG=Organization.ROOT_ID)

        response = self.client.post(self.url, {
            'workspace': str(self.team.id), 'user_group': str(group.id),
        }, format='json')

        self.assertEqual(response.status_code, 400, response.content)

    def test_rejects_duplicate_member(self) -> None:
        self.login(self.alice)

        response = self.client.post(self.url, {
            'workspace': str(self.team.id), 'user': str(self.bob.id),
        }, format='json')

        self.assertEqual(response.status_code, 400, response.content)

    def test_keeps_last_owner(self) -> None:
        self.login(self.alice)
        owner = self.member_of(self.alice)

        response = self.client.patch(f'{self.url}{owner.id}/', {'role': 'viewer'}, format='json')
        self.assertEqual(response.status_code, 400, response.content)
        response = self.client.delete(f'{self.url}{owner.id}/')
        self.assertEqual(response.status_code, 400, response.content)

    def test_role_change_cannot_move_membership(self) -> None:
        self.login(self.alice)
        member = self.member_of(self.bob)

        response = self.client.patch(f'{self.url}{member.id}/', {
            'role': 'viewer', 'user': str(self.carol.id),
        }, format='json')

        self.assertEqual(response.status_code, 200, response.content)
        member.refresh_from_db()
        self.assertEqual((member.user_id, member.role), (self.bob.id, WorkspaceRole.viewer))

    def test_non_member_sees_no_members(self) -> None:
        self.login(self.carol)

        response = self.client.get(self.url, {'workspace': str(self.team.id)})

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), [])
