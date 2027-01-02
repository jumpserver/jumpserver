import uuid

from django.test import TestCase
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.api.permission import PermissionViewSet
from rbac.api.role import (
    OrgRolePermissionsViewSet,
    RoleViewSet,
    SystemRolePermissionsViewSet,
)
from rbac.builtin import BuiltinRole
from rbac.models import Role, SystemRoleBinding
from users.models import User


class RBACInvalidUUIDParamsTests(TestCase):
    INVALID_UUIDS = (
        'not-a-uuid',
        'zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz',
        '12345678-1234-1234-1234-123456789012-extra',
    )

    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(username='rbac-invalid-uuid-admin')
        SystemRoleBinding.objects.create(user=self.user, role=BuiltinRole.system_admin.get_role())
        self.factory = APIRequestFactory()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_permission_list_and_tree_return_404_for_invalid_role(self) -> None:
        for path in ('/api/v1/rbac/permissions/', '/api/v1/rbac/permissions/tree/'):
            for bad_id in self.INVALID_UUIDS:
                with self.subTest(path=path, role=bad_id):
                    response = self.client.get(path, {'role': bad_id})
                    self.assertEqual(response.status_code, 404)

    def test_permission_tree_respects_scope(self) -> None:
        for scope in Role.Scope.values:
            with self.subTest(scope=scope):
                response = self.client.get('/api/v1/rbac/permissions/tree/', {'scope': scope})
                self.assertEqual(response.status_code, 200)
                titles = {node['title'] for node in response.json() if not node['isParent']}
                self.assertIn('rbac.view_permission', titles)
                self.assertEqual('rbac.view_systemrole' in titles, scope == Role.Scope.system)

    def test_permission_tree_rejects_invalid_scope(self) -> None:
        response = self.client.get('/api/v1/rbac/permissions/tree/', {'scope': 'invalid'})
        self.assertEqual(response.status_code, 400)

    def test_permission_list_valid_role_query_still_works(self) -> None:
        role = BuiltinRole.system_admin.get_role()
        view = PermissionViewSet.as_view({'get': 'list'})
        request = self.factory.get('/api/v1/rbac/permissions/', {'role': str(role.id)})
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response.status_code, 200)

    def test_role_create_invalid_clone_from_returns_201_without_cloned_permissions(self) -> None:
        view = RoleViewSet.as_view({'post': 'create'})
        for idx, bad_id in enumerate(self.INVALID_UUIDS):
            with self.subTest(clone_from=bad_id):
                name = f'cloned-invalid-{idx}-{uuid.uuid4().hex[:8]}'
                request = self.factory.post(
                    f'/api/v1/rbac/roles/?clone_from={bad_id}',
                    {'name': name, 'scope': Role.Scope.org},
                    format='json',
                )
                force_authenticate(request, user=self.user)
                response = view(request)
                self.assertEqual(response.status_code, 201)
                created = Role.objects.get(id=response.data['id'])
                self.assertEqual(created.permissions.count(), 0)

    def test_role_create_valid_clone_from_copies_permissions(self) -> None:
        source_role = BuiltinRole.org_admin.get_role()
        view = RoleViewSet.as_view({'post': 'create'})
        name = f'cloned-valid-{uuid.uuid4().hex[:8]}'
        request = self.factory.post(
            f'/api/v1/rbac/roles/?clone_from={source_role.id}',
            {'name': name, 'scope': Role.Scope.org},
            format='json',
        )
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response.status_code, 201)
        created = Role.objects.get(id=response.data['id'])
        self.assertEqual(created.permissions.count(), source_role.get_permissions().count())

    def test_nested_role_permissions_invalid_role_pk_returns_404_via_url_routing(self) -> None:
        for base in ('/api/v1/rbac/system-roles', '/api/v1/rbac/org-roles'):
            for bad_id in self.INVALID_UUIDS:
                for suffix in ('/permissions/', '/permissions/tree/'):
                    with self.subTest(url=f'{base}/{bad_id}{suffix}'):
                        response = self.client.get(f'{base}/{bad_id}{suffix}')
                        self.assertEqual(response.status_code, 404)

    def test_nested_role_permissions_invalid_role_pk_returns_404_direct_view(self) -> None:
        cases = (
            (SystemRolePermissionsViewSet, 'system_role_pk', '/api/v1/rbac/system-roles/bad/permissions/'),
            (OrgRolePermissionsViewSet, 'org_role_pk', '/api/v1/rbac/org-roles/bad/permissions/'),
        )
        for viewset_cls, kwarg_name, path in cases:
            view = viewset_cls.as_view({'get': 'list'})
            for bad_id in self.INVALID_UUIDS:
                with self.subTest(viewset=viewset_cls.__name__, pk=bad_id):
                    request = self.factory.get(path)
                    force_authenticate(request, user=self.user)
                    response = view(request, **{kwarg_name: bad_id})
                    self.assertEqual(response.status_code, 404)

    def test_permission_viewsets_enforce_rbac_before_role_lookup(self) -> None:
        plain_user = User.objects.create(username=f'rbac-plain-{uuid.uuid4().hex[:6]}')
        plain_client = APIClient()
        plain_client.force_authenticate(user=plain_user)
        for path, params in (
            ('/api/v1/rbac/permissions/', {'role': 'not-a-uuid'}),
            ('/api/v1/rbac/permissions/tree/', {'role': 'not-a-uuid'}),
            ('/api/v1/rbac/system-roles/not-a-uuid/permissions/', {}),
            ('/api/v1/rbac/org-roles/not-a-uuid/permissions/', {}),
        ):
            with self.subTest(path=path):
                response = plain_client.get(path, params)
                self.assertEqual(response.status_code, 403)

    def test_empty_role_and_clone_from_params_preserve_default_behavior(self) -> None:
        perm_view = PermissionViewSet.as_view({'get': 'list'})
        perm_req = self.factory.get('/api/v1/rbac/permissions/', {'role': ''})
        force_authenticate(perm_req, user=self.user)
        perm_resp = perm_view(perm_req)
        self.assertEqual(perm_resp.status_code, 200)
        self.assertTrue(len(perm_resp.data) > 0)

        role_view = RoleViewSet.as_view({'post': 'create'})
        role_req = self.factory.post(
            '/api/v1/rbac/roles/?clone_from=',
            {'name': f'empty-clone-{uuid.uuid4().hex[:8]}', 'scope': Role.Scope.org},
            format='json',
        )
        force_authenticate(role_req, user=self.user)
        role_resp = role_view(role_req)
        self.assertEqual(role_resp.status_code, 201)
        created = Role.objects.get(id=role_resp.data['id'])
        self.assertEqual(created.permissions.count(), 0)

        for viewset_cls, kwarg_name in (
            (SystemRolePermissionsViewSet, 'system_role_pk'),
            (OrgRolePermissionsViewSet, 'org_role_pk'),
        ):
            with self.subTest(viewset=viewset_cls.__name__):
                nested_view = viewset_cls.as_view({'get': 'list'})
                nested_req = self.factory.get('/api/v1/rbac/roles/permissions/')
                force_authenticate(nested_req, user=self.user)
                nested_resp = nested_view(nested_req, **{kwarg_name: ''})
                self.assertEqual(nested_resp.status_code, 200)
                self.assertEqual(nested_resp.data, [])
