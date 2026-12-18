from unittest.mock import patch

from django.core.cache.backends.locmem import LocMemCache
from django.test import TestCase

from assets.models import Asset, Node, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org
from perms.models import AssetPermission
from perms.utils.user_perm import UserPermAssetUtil
from rbac.const import Scope
from rbac.models import Role, RoleBinding
from users.models import User, UserGroup


class ListAssetGrantTests(TestCase):
    def setUp(self) -> None:
        cache = LocMemCache('test-list-asset-grants', {})
        self.addCleanup(cache.clear)
        self.enterContext(patch('perms.utils.user_perm.cache', cache))
        orgs = [Organization(name=f'List grants {i}') for i in range(3)]
        Organization.objects.bulk_create(orgs)
        self.org, self.other, self.unjoined = orgs
        self.enterContext(patch.object(Organization, 'orgs_mapping', {str(o.pk): o for o in orgs}))
        self.enterContext(tmp_to_org(self.org))
        self.user = User(username='list-reader', name='Reader', email='list-reader@example.invalid')
        User.objects.bulk_create([self.user])
        role = Role(name='List reader', scope=Scope.org)
        Role.objects.bulk_create([role])
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=self.user, org=org, role=role, scope=Scope.org)
            for org in (self.org, self.other)
        ])
        self.platform = Platform.objects.create(name='Grant platform', category='host', type='linux')
        self.root, self.parent, self.child, self.sibling = Node.objects.bulk_create([
            Node(key=key, parent_key=key.rpartition(':')[0], value=key)
            for key in ('7301', '7301:1', '7301:1:1', '7301:10')
        ])

    def asset(self, name: str, *nodes: Node) -> Asset:
        asset = Asset(name=name, address='192.0.2.1', platform=self.platform)
        Asset.objects.bulk_create([asset])
        if nodes:
            Asset.nodes.through.objects.bulk_create([
                Asset.nodes.through(asset_id=asset.pk, node_id=node.pk) for node in nodes
            ])
        return asset

    def grant(self, name: str) -> AssetPermission:
        grant = AssetPermission.objects.create(name=name)
        grant.users.add(self.user)
        return grant

    def check_assets(self, *expected: Asset) -> None:
        util = UserPermAssetUtil(self.user)
        assets = util.get_list_assets()
        self.assertCountEqual(assets, expected)
        self.assertCountEqual(assets, util.get_all_assets())

    def test_direct_grants_do_not_join_nodes_or_require_distinct(self) -> None:
        direct = self.asset('direct', self.parent, self.child)
        self.asset('unrelated', self.parent)
        self.grant('first').assets.add(direct)
        self.grant('second').assets.add(direct)
        assets = UserPermAssetUtil(self.user).get_list_assets()
        self.assertEqual(assets.count(), 1)
        self.assertEqual(list(assets), [direct])
        sql = str(assets.query)
        self.assertNotIn('DISTINCT', sql.upper())
        self.assertNotIn(Asset.nodes.through._meta.db_table, sql)

    def test_overlapping_user_group_and_node_grants_return_each_asset_once(self) -> None:
        direct = self.asset('direct')
        overlap = self.asset('overlap', self.parent, self.child)
        descendant = self.asset('descendant', self.child)
        self.asset('similar prefix', self.sibling)
        self.grant('direct').assets.add(direct, overlap)
        group = UserGroup.objects.create(name='List readers')
        self.user.groups.add(group)
        grouped = AssetPermission.objects.create(name='group subtree')
        grouped.user_groups.add(group)
        grouped.nodes.add(self.parent, self.child)
        grouped.assets.add(overlap)
        self.check_assets(direct, overlap, descendant)
        assets = UserPermAssetUtil(self.user).get_list_assets()
        self.assertNotIn('DISTINCT', str(assets.query).upper())
        self.assertEqual(assets.count(), 3)
        self.assertEqual(list(assets.order_by('name')[1:]), [direct, overlap])

    def test_empty_permissions_ignore_stale_root_node_keys(self) -> None:
        self.asset('hidden', self.root)
        inactive = AssetPermission.objects.create(name='inactive', is_active=False)
        inactive.users.add(self.user)
        inactive.nodes.add(self.root)
        self.check_assets()
        util = UserPermAssetUtil(self.user, perm_ids=())
        with patch.object(util, 'get_direct_node_keys', return_value=(self.root.key,)) as keys:
            self.assertEqual(list(util.get_list_assets()), [])
            keys.assert_not_called()

    def test_current_org_root_grant_does_not_extend_to_other_orgs(self) -> None:
        local = self.asset('local', self.child)
        self.grant('local root').nodes.add(self.root)
        with tmp_to_org(self.other):
            other = self.asset('other direct')
            self.asset('other hidden')
            self.grant('other direct').assets.add(other)
        with tmp_to_org(self.unjoined):
            hidden = self.asset('no membership')
            self.grant('outside membership').assets.add(hidden)
        self.check_assets(local)
        with tmp_to_org(self.other):
            self.check_assets(other)
        with tmp_to_root_org():
            self.check_assets(local, other)

    def test_current_org_root_grant_includes_assets_without_node_links(self) -> None:
        unlinked = self.asset('unlinked')
        self.grant('root').nodes.add(self.root)
        self.check_assets(unlinked)
