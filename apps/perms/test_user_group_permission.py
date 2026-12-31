from datetime import timedelta

from django.utils import timezone
from rest_framework.test import APITestCase

from assets.models import Asset, Node, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org
from perms.models import AssetPermission
from users.models import User, UserGroup


class UserGroupGrantedNodeAssetsTests(APITestCase):
    def setUp(self) -> None:
        self.org = Organization.default()
        with tmp_to_org(self.org):
            self.admin = User.objects.create(
                username='ug-perm-admin',
                name='UG Perm Admin',
                email='ug-perm-admin@example.com',
                is_superuser=True,
            )
            self.org.add_member(self.admin)
            self.platform = Platform.objects.create(
                name='UG Perm Linux', category='host', type='linux',
            )
            self.root = Node.org_root()
            self.child = self.root.create_child('ug-child')
            self.grandchild = self.child.create_child('ug-grandchild')
            self.sibling = self.root.create_child('ug-sibling')

            self.child_asset = Asset.objects.create(
                name='ug-child-asset', address='192.0.2.10', platform=self.platform,
            )
            self.child_asset.nodes.add(self.child)

            self.grandchild_asset = Asset.objects.create(
                name='ug-grandchild-asset', address='192.0.2.11', platform=self.platform,
            )
            self.grandchild_asset.nodes.add(self.grandchild)

            self.multi_node_asset = Asset.objects.create(
                name='ug-multi-node-asset', address='192.0.2.12', platform=self.platform,
            )
            self.multi_node_asset.nodes.add(self.child, self.sibling)

            self.group = UserGroup.objects.create(name='ug-perm-group')

        self.client.force_authenticate(self.admin)
        self.client.defaults['HTTP_X_JMS_ORG'] = str(self.org.id)

    def _node_assets_url(self, node: Node) -> str:
        return f'/api/v1/perms/user-groups/{self.group.id}/nodes/{node.id}/assets/'

    def test_ancestor_node_grant_includes_descendant_node_assets_without_duplicates(self) -> None:
        with tmp_to_org(self.org):
            perm = AssetPermission.objects.create(name='ug-root-perm')
            perm.user_groups.add(self.group)
            perm.nodes.add(self.root)

        root_resp = self.client.get(self._node_assets_url(self.root))
        self.assertEqual(root_resp.status_code, 200, root_resp.content)
        root_ids = [item['id'] for item in root_resp.json()]
        self.assertEqual(len(root_ids), len(set(root_ids)))
        self.assertEqual(
            set(root_ids),
            {str(self.child_asset.id), str(self.grandchild_asset.id), str(self.multi_node_asset.id)},
        )

        child_resp = self.client.get(self._node_assets_url(self.child))
        self.assertEqual(child_resp.status_code, 200, child_resp.content)
        child_ids = [item['id'] for item in child_resp.json()]
        self.assertEqual(len(child_ids), len(set(child_ids)))
        self.assertEqual(
            set(child_ids),
            {str(self.child_asset.id), str(self.grandchild_asset.id), str(self.multi_node_asset.id)},
        )

        grandchild_resp = self.client.get(self._node_assets_url(self.grandchild))
        self.assertEqual(grandchild_resp.status_code, 200, grandchild_resp.content)
        self.assertEqual(
            [item['id'] for item in grandchild_resp.json()],
            [str(self.grandchild_asset.id)],
        )

    def test_expired_or_inactive_ancestor_grant_is_ignored(self) -> None:
        with tmp_to_org(self.org):
            expired_perm = AssetPermission.objects.create(
                name='ug-expired-perm',
                date_expired=timezone.now() - timedelta(days=1),
            )
            expired_perm.user_groups.add(self.group)
            expired_perm.nodes.add(self.root)

            inactive_perm = AssetPermission.objects.create(
                name='ug-inactive-perm',
                is_active=False,
            )
            inactive_perm.user_groups.add(self.group)
            inactive_perm.nodes.add(self.root)

        resp = self.client.get(self._node_assets_url(self.child))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), [])

    def test_descendant_and_direct_asset_grants_still_work_when_ancestor_not_granted(self) -> None:
        with tmp_to_org(self.org):
            perm = AssetPermission.objects.create(name='ug-partial-perm')
            perm.user_groups.add(self.group)
            perm.nodes.add(self.grandchild)
            perm.assets.add(self.child_asset)

        resp = self.client.get(self._node_assets_url(self.child))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            {item['id'] for item in resp.json()},
            {str(self.child_asset.id), str(self.grandchild_asset.id)},
        )
