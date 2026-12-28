import uuid

from django.test import TestCase
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from assets.models import Asset, FavoriteAsset, FavoriteFolder, Node, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org
from perms.api.user_permission.assets import UserAllPermedAssetsApi, UserFavoriteAssetsApi
from perms.models import AssetPermission
from rbac.builtin import BuiltinRole
from rbac.models import SystemRoleBinding
from users.models import User


class UserPermedAssetsInvalidUUIDQueryParamsTests(TestCase):
    INVALID_UUIDS = (
        'not-a-uuid',
        'zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz',
        '12345678-1234-1234-1234-123456789012-extra',
    )

    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        self.superuser = User.objects.create(username='perms-invalid-uuid-superuser')
        self.org.add_member(self.superuser, role=BuiltinRole.org_admin)
        SystemRoleBinding.objects.create(user=self.superuser, role=BuiltinRole.system_admin.get_role())
        self.platform = Platform.objects.create(name='Perm UUID Linux', category='host', type='linux')
        self.node = Node.org_root()
        self.asset = Asset.objects.create(name='perm-uuid-host', address='192.0.2.95', platform=self.platform)
        self.asset.nodes.add(self.node)
        self.perm = AssetPermission.objects.create(name=f'perm-uuid-{uuid.uuid4().hex[:6]}')
        self.perm.users.add(self.superuser)
        self.perm.nodes.add(self.node)
        self.factory = APIRequestFactory()
        self.client = APIClient()
        self.client.force_authenticate(user=self.superuser)

    def test_superuser_invalid_id_query_returns_400_instead_of_500(self) -> None:
        view = UserAllPermedAssetsApi.as_view()
        for bad_id in self.INVALID_UUIDS:
            with self.subTest(id=bad_id):
                request = self.factory.get('/api/v1/perms/users/self/assets/', {'id': bad_id})
                force_authenticate(request, user=self.superuser)
                response = view(request, user='self')
                self.assertEqual(response.status_code, 400)
                self.assertIn('id', response.data)

    def test_superuser_valid_id_query_returns_matching_asset(self) -> None:
        view = UserAllPermedAssetsApi.as_view()
        request = self.factory.get('/api/v1/perms/users/self/assets/', {'id': str(self.asset.id)})
        force_authenticate(request, user=self.superuser)
        response = view(request, user='self')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data], [str(self.asset.id)])

    def test_invalid_node_id_query_returns_404_instead_of_returning_all_assets(self) -> None:
        view = UserAllPermedAssetsApi.as_view()
        for bad_id in self.INVALID_UUIDS:
            with self.subTest(node_id=bad_id):
                request = self.factory.get('/api/v1/perms/users/self/assets/', {'node_id': bad_id})
                force_authenticate(request, user=self.superuser)
                response = view(request, user='self')
                self.assertEqual(response.status_code, 404)

    def test_valid_node_id_query_returns_node_assets(self) -> None:
        view = UserAllPermedAssetsApi.as_view()
        request = self.factory.get('/api/v1/perms/users/self/assets/', {'node_id': str(self.node.id)})
        force_authenticate(request, user=self.superuser)
        response = view(request, user='self')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data], [str(self.asset.id)])

    def test_invalid_zone_and_user_path_do_not_raise_500(self) -> None:
        for bad_id in self.INVALID_UUIDS:
            with self.subTest(zone=bad_id):
                resp = self.client.get('/api/v1/perms/users/self/assets/', {'zone': bad_id})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), [])
            with self.subTest(user_pk=bad_id):
                resp = self.client.get(f'/api/v1/perms/users/{bad_id.strip()}/assets/')
                self.assertEqual(resp.status_code, 404)

    def test_favorite_assets_invalid_folder_id_returns_empty_list(self) -> None:
        folder = FavoriteFolder.objects.create(user=self.superuser, name='fav-folder')
        FavoriteAsset.objects.create(user=self.superuser, asset=self.asset, folder=folder)
        view = UserFavoriteAssetsApi.as_view()
        for bad_id in self.INVALID_UUIDS:
            with self.subTest(folder_id=bad_id):
                request = self.factory.get('/api/v1/perms/users/self/assets/favorite/', {'folder_id': bad_id})
                force_authenticate(request, user=self.superuser)
                response = view(request, user='self')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, [])

    def test_favorite_assets_valid_folder_id_returns_matching_favorites(self) -> None:
        folder = FavoriteFolder.objects.create(user=self.superuser, name='fav-folder-valid')
        FavoriteAsset.objects.create(user=self.superuser, asset=self.asset, folder=folder)
        view = UserFavoriteAssetsApi.as_view()
        request = self.factory.get('/api/v1/perms/users/self/assets/favorite/', {'folder_id': str(folder.id)})
        force_authenticate(request, user=self.superuser)
        response = view(request, user='self')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data], [str(self.asset.id)])

    def test_node_children_with_assets_tree_invalid_id_does_not_raise_500(self) -> None:
        for bad_id in self.INVALID_UUIDS:
            with self.subTest(id=bad_id):
                resp = self.client.get(
                    '/api/v1/perms/users/self/nodes/children-with-assets/tree/',
                    {'id': bad_id},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), [])

    def test_empty_uuid_query_params_preserve_default_queries(self) -> None:
        view = UserAllPermedAssetsApi.as_view()
        for param in ('id', 'node_id', 'zone'):
            with self.subTest(endpoint='assets', param=param):
                request = self.factory.get('/api/v1/perms/users/self/assets/', {param: ''})
                force_authenticate(request, user=self.superuser)
                response = view(request, user='self')
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row['id'] for row in response.data], [str(self.asset.id)])

        folder = FavoriteFolder.objects.create(user=self.superuser, name='fav-folder-empty')
        FavoriteAsset.objects.create(user=self.superuser, asset=self.asset, folder=folder)
        fav_view = UserFavoriteAssetsApi.as_view()
        fav_request = self.factory.get('/api/v1/perms/users/self/assets/favorite/', {'folder_id': ''})
        force_authenticate(fav_request, user=self.superuser)
        fav_response = fav_view(fav_request, user='self')
        self.assertEqual(fav_response.status_code, 200)
        self.assertEqual([row['id'] for row in fav_response.data], [str(self.asset.id)])

        tree_resp = self.client.get(
            '/api/v1/perms/users/self/nodes/children-with-assets/tree/',
            {'id': ''},
        )
        self.assertEqual(tree_resp.status_code, 200)
        self.assertTrue(len(tree_resp.json()) > 0)
