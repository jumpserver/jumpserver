from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from assets.models import Asset, MyAsset, Platform, Protocol
from orgs.models import Organization
from orgs.utils import tmp_to_org
from perms.api.user_permission.tree.asset import UserAllPermedAssetsAsTreeApi, UserUngroupAssetsAsTreeApi
from perms.models import AssetPermission
from rbac.builtin import BuiltinRole
from users.models import User


class AssetTreeProjectionTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(username='asset-tree-reader')
        self.user.system_roles.add(BuiltinRole.system_user.get_role())
        self.org.add_member(self.user)
        self.platform = Platform.objects.create(name='Tree test', category='host', type='linux')
        self.first, self.second, self.hidden = Asset.objects.bulk_create([
            Asset(name=f'tree-{i}', address=f'192.0.2.{i}', platform=self.platform, org_id=self.org.id,
                  is_active=i != 1, gathered_info={'notes': 'not needed by the tree'})
            for i in range(1, 4)
        ])
        grant = AssetPermission.objects.create(name='Tree grants', accounts=['@ALL'])
        grant.users.add(self.user)
        grant.assets.add(self.first, self.second)
        Protocol.objects.create(asset=self.first, name='sftp', port=22)
        MyAsset.objects.create(user=self.user, asset=self.first, name='tree-alias', comment='custom note')

    def tree(self, *, ungroup: bool = False, **params: str) -> list[dict]:
        path = 'ungroup/assets/tree/' if ungroup else 'assets/tree/'
        view = UserUngroupAssetsAsTreeApi if ungroup else UserAllPermedAssetsAsTreeApi
        request = APIRequestFactory().get('/api/v1/perms/users/self/' + path, {'order': 'name', **params})
        force_authenticate(request, user=self.user)
        response = view.as_view()(request, user='self')
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_tree_preserves_permissions_custom_order_and_metadata(self) -> None:
        ordinary, custom = self.tree()
        self.assertEqual(ordinary['id'], str(self.second.pk))
        self.assertFalse(ordinary['meta']['data']['sftp'])
        self.assertEqual(custom, {
            'id': str(self.first.pk), 'name': 'tree-alias', 'pId': 'root',
            'title': '192.0.2.1\ncustom note', 'isParent': False, 'open': False,
            'iconSkin': self.first.get_icon_skin(), 'chkDisabled': True,
            'meta': {'type': 'asset', 'data': {
                'platform_type': 'linux', 'icon_url': self.platform.icon_url,
                'org_name': self.org.name, 'sftp': True,
                'name': 'tree-alias', 'address': '192.0.2.1',
            }},
        })
        self.assertEqual(self.tree(search='custom'), [custom])
        self.assertEqual(self.tree(protocols='sftp'), [custom])
        self.assertEqual(self.tree(id=str(self.hidden.pk)), [])
        with self.settings(PERM_SINGLE_ASSET_TO_UNGROUP_NODE=True):
            self.assertEqual(self.tree(ungroup=True, order='-name'), [custom, ordinary])
        with self.settings(PERM_SINGLE_ASSET_TO_UNGROUP_NODE=False):
            self.assertEqual(self.tree(ungroup=True), [])

    def test_tree_omits_wide_columns_and_list_prefetches(self) -> None:
        self.tree()
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(len(self.tree(search='tree-')), 2)
        statements = [query['sql'] for query in queries.captured_queries]
        quote = connection.ops.quote_name
        reads = [sql for sql in statements if f'FROM {quote(Asset._meta.db_table)}' in sql]
        self.assertEqual(len(reads), 1)
        for column in ('gathered_info', 'custom_info', 'date_last_login'):
            self.assertNotIn(column, reads[0])
        platforms = [sql for sql in statements if f'FROM {quote(Platform._meta.db_table)}' in sql]
        self.assertEqual(sum('icon_file' in sql for sql in platforms), 1)
        sql = ' '.join(statements)
        self.assertNotIn(f'FROM {quote("assets_node")}', sql)
        self.assertNotIn('labels_labeledresource', sql)
        self.assertNotIn('assets_zone', sql)
