import uuid

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from assets.models import Asset, Node, Platform
from common.decorators import drain_delayed_callbacks
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


class NodeMoveAssetMappingCacheTests(TestCase):
    """Moving a node changes its key and its descendants' keys.

    The node-asset mapping cache is keyed by node key, so every moved node
    must trigger an invalidation of the organization's cached mapping.
    """

    def setUp(self) -> None:
        self.org = Organization.default()
        user = User.objects.create(
            username='node-move-asset-mapping-admin',
            name='Node move asset mapping admin',
        )
        self.org.add_member(user, role=BuiltinRole.org_admin)
        self.client = APIClient()
        self.client.force_authenticate(user)
        self.client.credentials(HTTP_X_JMS_ORG=str(self.org.id))

        with tmp_to_org(self.org):
            platform = Platform.objects.create(
                name='Node move asset mapping platform',
                category='host',
                type='linux',
            )
            self.parent_a = Node.org_root().create_child('Parent A')
            self.parent_b = Node.org_root().create_child('Parent B')
            self.moved = self.parent_a.create_child('Moved')
            self.child = self.moved.create_child('Child')
            self.asset = Asset.objects.create(
                name='node-move-asset-mapping-asset',
                address='192.0.2.10',
                platform=platform,
            )
            self.child_asset = Asset.objects.create(
                name='node-move-asset-mapping-child-asset',
                address='192.0.2.11',
                platform=platform,
            )
            self.moved.assets.add(self.asset)
            self.child.assets.add(self.child_asset)

    def _cache_key(self, org_id: str | uuid.UUID) -> str:
        return Node._get_cache_key_for_node_all_asset_ids_mapping(str(org_id))

    def _preheat_mapping(self) -> None:
        Node.expire_all_orgs_node_all_asset_ids_memory_mapping()
        cache.delete(self._cache_key(self.org.id))
        cache.delete(self._cache_key(Organization.ROOT_ID))

        mapping = Node.get_node_all_asset_ids_mapping(str(self.org.id))
        self.assertIn(str(self.asset.id), mapping[self.moved.key])
        self.assertIn(str(self.child_asset.id), mapping[self.child.key])
        self.assertIsNotNone(cache.get(self._cache_key(self.org.id)))

    def _move_node(self, node: Node, parent: Node) -> None:
        with drain_delayed_callbacks(), self.captureOnCommitCallbacks(execute=True):
            node.parent = parent

    def _assert_moved_node_mapping(self) -> None:
        self.moved.refresh_from_db()
        self.child.refresh_from_db()
        self.parent_a.refresh_from_db()
        self.parent_b.refresh_from_db()

        # The invalidation must be scheduled after the move, regardless of
        # whether the save happened through the model or the API.
        self.assertIsNone(
            cache.get(self._cache_key(self.org.id)),
            'node-asset mapping cache was not expired after moving the node',
        )

        # Simulate the cross-process memory invalidation from the pubsub
        # broadcast, then verify the mapping is regenerated from the new keys.
        Node.expire_all_orgs_node_all_asset_ids_memory_mapping()

        moved_asset_ids = self.moved.get_all_asset_ids()
        child_asset_ids = self.child.get_all_asset_ids()
        old_parent_asset_ids = self.parent_a.get_all_asset_ids()
        new_parent_asset_ids = self.parent_b.get_all_asset_ids()

        self.assertIn(str(self.asset.id), moved_asset_ids)
        self.assertIn(str(self.child_asset.id), moved_asset_ids)
        self.assertIn(str(self.child_asset.id), child_asset_ids)
        self.assertIn(str(self.asset.id), new_parent_asset_ids)
        self.assertIn(str(self.child_asset.id), new_parent_asset_ids)
        self.assertNotIn(str(self.asset.id), old_parent_asset_ids)
        self.assertNotIn(str(self.child_asset.id), old_parent_asset_ids)

    def test_model_parent_move_expires_node_asset_mapping(self) -> None:
        self._preheat_mapping()

        old_key = self.moved.key
        self._move_node(self.moved, self.parent_b)

        self.assertNotEqual(self.moved.key, old_key)
        self._assert_moved_node_mapping()

    def test_api_parent_move_expires_node_asset_mapping(self) -> None:
        self._preheat_mapping()

        old_key = self.moved.key
        with drain_delayed_callbacks(), self.captureOnCommitCallbacks(execute=True):
            response = self.client.put(
                f'/api/v1/assets/nodes/{self.parent_b.pk}/children/add/',
                {'nodes': [str(self.moved.pk)]},
                format='json',
            )
        self.assertEqual(response.status_code, 200, response.content)

        self.moved.refresh_from_db()
        self.assertNotEqual(self.moved.key, old_key)
        self._assert_moved_node_mapping()
