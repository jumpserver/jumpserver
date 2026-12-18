from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from assets.models import Asset, MyAsset, Node, Platform
from labels.models import Label, LabeledResource
from orgs.models import Organization
from orgs.utils import tmp_to_org
from perms.api.user_permission.assets import UserAllPermedAssetsApi
from perms.models import AssetPermission
from perms.utils import UserPermAssetUtil
from rbac.builtin import BuiltinRole
from users.models import User


class GrantedPageTests(TestCase):
    def setUp(self) -> None:
        org = Organization.default()
        self.enterContext(tmp_to_org(org))
        self.user = User.objects.create(username='page-reader')
        self.user.system_roles.add(BuiltinRole.system_user.get_role())
        org.add_member(self.user)
        platform = Platform.objects.create(name='Page test', category='host', type='linux')
        self.first, self.second, self.hidden = Asset.objects.bulk_create([
            Asset(name=f'host-{i}', address=f'192.0.2.{i}', org_id=org.id,
                  platform=platform, comment='original') for i in range(1, 4)
        ])
        grant = AssetPermission.objects.create(name='Page grants', accounts=['@ALL'])
        grant.users.add(self.user)
        grant.assets.add(self.first, self.second)
        root = Node.org_root()
        Asset.nodes.through.objects.bulk_create([
            Asset.nodes.through(asset_id=a.pk, node_id=root.pk) for a in (self.first, self.second)
        ], ignore_conflicts=True)
        label = Label.objects.create(name='env', value='qa')
        LabeledResource.objects.create(label=label, resource=self.first)
        MyAsset.objects.create(user=self.user, asset=self.first, name='renamed', comment='personal')
        MyAsset.objects.create(user=self.user, asset=self.second, name='', comment='')
        other = User.objects.create(username='another-reader', email='other@example.org')
        MyAsset.objects.create(user=other, asset=self.second, name='private', comment='unrelated')

    def fetch(self, **params: str | int) -> Response:
        request = APIRequestFactory().get(
            '/api/v1/perms/users/self/assets/', {'limit': 20, 'order': 'name', **params}
        )
        force_authenticate(request, user=self.user)
        return UserAllPermedAssetsApi.as_view()(request, user='self')

    def page(self, **params: str | int) -> dict:
        response = self.fetch(**params)
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_projection_matches_normal_page_including_user_overrides(self) -> None:
        first, last = self.page()['results']
        self.assertEqual((first['name'], first['comment']), ('host-2', 'original'))
        self.assertEqual((last['name'], last['comment']), ('renamed', 'personal'))
        self.assertTrue(last['nodes'])
        self.assertTrue(last['labels'])
        self.assertEqual(self.page(search='private')['count'], 0)
        cases: list[dict[str, str | int]] = [
            {}, {'order': '-name', 'offset': 1, 'limit': 1}, {'search': 'personal'},
            {'fields': 'name,comment'}, {'fields!': 'labels,platform,nodes'}, {'offset': 10},
        ]
        for params in cases:
            with self.subTest(params=params):
                with patch.object(UserAllPermedAssetsApi, '_can_project_page', return_value=False):
                    expected = self.page(**params)
                self.assertEqual(self.page(**params), expected)

    def test_search_only_loads_requested_fields(self) -> None:
        self.page()
        with self.settings(ASSET_SIZE='large'), CaptureQueriesContext(connection) as queries:
            data = self.page(fields='id,name,address', search='host-')
        self.assertEqual(data['count'], 2)
        sql = ' '.join(q['sql'] for q in queries.captured_queries)
        for name in ('assets_platform', 'assets_asset_nodes', 'labels_labeledresource', 'gathered_info'):
            self.assertNotIn(name, sql)
        table = connection.ops.quote_name(MyAsset._meta.db_table)
        self.assertIn(f'JOIN {table}', sql)
        self.assertNotIn(f'FROM {table}', sql)

    def test_full_list_queries_do_not_scale_with_page_length(self) -> None:
        self.page()
        with CaptureQueriesContext(connection) as one:
            self.page(limit=1)
        with CaptureQueriesContext(connection) as two:
            self.page(limit=2)
        self.assertEqual(len(one), len(two))

    def test_permission_denied_before_building_grants(self) -> None:
        with patch.object(User, 'has_perms', return_value=False) as check, \
                patch.object(UserPermAssetUtil, 'get_list_assets') as grants:
            self.assertEqual(self.fetch().status_code, 403)
        check.assert_called_once_with(['perms.view_myassets'])
        grants.assert_not_called()

    def test_other_ordering_and_explicit_ids_keep_original_path(self) -> None:
        with patch.object(UserPermAssetUtil, 'get_list_assets') as grants:
            self.assertEqual(self.page(order='address')['count'], 2)
            self.assertEqual(self.page(id=str(self.hidden.pk))['count'], 0)
        grants.assert_not_called()
