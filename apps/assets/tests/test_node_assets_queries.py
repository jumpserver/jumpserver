import json

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.renderers import JSONRenderer
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models import Account
from assets.models import Asset, DirectoryService, Node, Platform, Protocol, Zone
from assets.serializers.asset.common import AssetSerializer
from labels.models import Label, LabeledResource
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


class NodeAssetsQueryTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.default()
        self.user = User.objects.create(
            username='node-assets-query-admin', name='Node assets query admin',
        )
        self.org.add_member(self.user, role=BuiltinRole.org_admin)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.client.credentials(HTTP_X_JMS_ORG=str(self.org.id))

        with tmp_to_org(self.org):
            platform = Platform.objects.create(
                name='Node assets query platform', category='host', type='linux',
            )
            self.node = Node.org_root().create_child('Node assets query')
            self.child_node = self.node.create_child('Node assets query child')
            zone = Zone.objects.create(name='Node assets query zone')
            label = Label.objects.create(name='env', value='qa')
            directory = DirectoryService.objects.create(
                name='node-assets-query-directory',
                address='192.0.2.200',
                platform=platform,
            )
            self.assets = Asset.objects.bulk_create([
                Asset(
                    name=f'node-assets-query-{i}',
                    address=f'192.0.2.{i}',
                    platform=platform,
                    zone=zone,
                    owner=self.user,
                    org_id=self.org.id,
                )
                for i in range(10)
            ])
            self.node.assets.add(*self.assets)
            self.child_node.assets.add(self.assets[-1])
            self.child_only_asset = Asset.objects.create(
                name='node-assets-query-child-only',
                address='192.0.2.201',
                platform=platform,
                zone=zone,
                owner=self.user,
                org_id=self.org.id,
            )
            self.child_node.assets.add(self.child_only_asset)
            Protocol.objects.bulk_create([
                Protocol(asset=asset, name='ssh', port=22)
                for asset in self.assets
            ])
            for asset in self.assets:
                LabeledResource.objects.create(label=label, resource=asset)
                asset.directory_services.add(directory)
            Account.objects.bulk_create([
                Account(
                    asset=self.assets[0], username='direct', name='direct',
                    org_id=self.org.id,
                ),
                Account(
                    asset=directory, username='ds', name='ds',
                    org_id=self.org.id,
                ),
            ])

    def _url(self, node: Node) -> str:
        return f'/api/v1/assets/nodes/{node.pk}/assets/'

    def _warm_up(self) -> None:
        response = self.client.get(self._url(self.node), {'limit': 1})
        self.assertEqual(response.status_code, 200, response.content)

    def test_page_query_count_is_independent_of_page_size(self) -> None:
        self._warm_up()
        with CaptureQueriesContext(connection) as small_page:
            small_response = self.client.get(self._url(self.node), {'limit': 1})
        with CaptureQueriesContext(connection) as large_page:
            large_response = self.client.get(self._url(self.node), {'limit': 10})

        self.assertEqual(small_response.status_code, 200, small_response.content)
        self.assertEqual(large_response.status_code, 200, large_response.content)
        self.assertEqual(len(small_response.json()['results']), 1)
        self.assertEqual(len(large_response.json()['results']), 10)
        self.assertEqual(large_response.json()['count'], 10)
        self.assertEqual(
            len(small_page.captured_queries), len(large_page.captured_queries),
        )

    def test_unpaginated_list_returns_batched_rows(self) -> None:
        response = self.client.get(self._url(self.node))
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 10)
        self.assertTrue(all('accounts_amount' in row for row in data))

    def test_rows_match_standard_asset_serializer(self) -> None:
        response = self.client.get(self._url(self.node), {'limit': 10})
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data['count'], 10)
        results = {row['id']: row for row in data['results']}
        request = APIRequestFactory().get(self._url(self.node), {'limit': 10})
        with tmp_to_org(self.org):
            for asset in self.assets:
                fresh = Asset.objects.get(pk=asset.pk)
                expected = json.loads(JSONRenderer().render(
                    AssetSerializer(fresh, context={'request': request}).data,
                ))
                self.assertEqual(results[str(asset.pk)], expected)

        first = results[str(self.assets[0].pk)]
        self.assertEqual(first['accounts_amount'], 2)
        self.assertEqual(first['labels'][0]['value'], 'qa')
        self.assertEqual(first['protocols'][0]['name'], 'ssh')
        self.assertEqual(first['nodes_display'], [self.node.full_value])

    def test_all_includes_assets_from_descendant_nodes(self) -> None:
        self._warm_up()
        with CaptureQueriesContext(connection) as directly_in_node:
            direct = self.client.get(self._url(self.node), {'limit': 100})
        with CaptureQueriesContext(connection) as including_descendants:
            all_assets = self.client.get(self._url(self.node), {'all': 1, 'limit': 100})

        self.assertEqual(direct.status_code, 200, direct.content)
        self.assertEqual(all_assets.status_code, 200, all_assets.content)
        self.assertEqual(direct.json()['count'], 10)
        self.assertEqual(all_assets.json()['count'], 11)
        self.assertEqual(len(all_assets.json()['results']), 11)
        self.assertEqual(
            len(directly_in_node.captured_queries),
            len(including_descendants.captured_queries),
        )
