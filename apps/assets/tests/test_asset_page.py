from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Account
from assets.api.asset.asset import AssetViewSet
from assets.models import Asset, DirectoryService, Node, Platform, Protocol
from assets.serializers.asset.page import AssetPageSerializer
from common.api.mixin import QuerySetMixin
from labels.models import Label, LabeledResource
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


class AssetPageTests(TestCase):
    url = '/api/v1/assets/assets/'

    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(username='asset-page-auditor', name='Auditor')
        self.org.add_member(self.user, role=BuiltinRole.org_auditor)
        platform = Platform.objects.create(name='Page test', category='host', type='linux')
        self.assets = Asset.objects.bulk_create([
            Asset(name=f'page-{i}', address=f'192.0.2.{i}', platform=platform, org_id=self.org.id,
                  owner=self.user if i == 1 else None, gathered_info={'test': 'not in list'})
            for i in range(1, 4)
        ])
        self.factory = APIRequestFactory()

    def get_page(self, **params: str | int) -> dict:
        request = self.factory.get(self.url, {'limit': 20, 'order': 'name', **params})
        force_authenticate(request, user=self.user)
        response = AssetViewSet.as_view({'get': 'list'})(request)
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_id_page_and_projection_omit_unrequested_columns_and_relations(self) -> None:
        with CaptureQueriesContext(connection) as queries:
            data = self.get_page(fields='id,name,address', offset=1, limit=1)
        self.assertEqual(data['count'], 3)
        self.assertEqual(data['results'], [{
            'id': str(self.assets[1].id), 'name': 'page-2', 'address': '192.0.2.2',
        }])
        sql = [item['sql'] for item in queries.captured_queries]
        reads = [s for s in sql if 'assets_asset' in s and 'COUNT(' not in s.upper() and 'SELECT' in s]
        self.assertEqual(len(reads), 2)
        columns = reads[0].split(' FROM ')[0]
        self.assertIn('org_id', columns)
        self.assertNotIn('address', columns)
        for table in ('accounts_account', 'assets_protocol', 'assets_node', 'labels_labeledresource'):
            self.assertNotIn(table, ' '.join(sql))
        for column in ('gathered_info', 'custom_info', 'comment'):
            self.assertNotIn(column, ' '.join(reads))

    def test_full_page_matches_standard_serializer_with_shared_directory(self) -> None:
        one, two, _ = self.assets
        root = Node.org_root()
        Asset.nodes.through.objects.bulk_create([
            Asset.nodes.through(asset_id=a.pk, node_id=root.pk) for a in (one, two)
        ], ignore_conflicts=True)
        label = Label.objects.create(name='env', value='qa')
        LabeledResource.objects.create(label=label, resource=one)
        Protocol.objects.create(asset=one, name='ssh', port=22)
        directory = DirectoryService.objects.create(
            name='shared-directory', address='192.0.2.20', platform=one.platform,
        )
        one.directory_services.add(directory)
        two.directory_services.add(directory)
        Account.objects.bulk_create([
            Account(asset=a, username='demo', name='demo', org_id=self.org.pk) for a in (one, directory)
        ])
        data = self.get_page(search='page-')
        with patch.object(AssetViewSet, '_can_use_asset_page', return_value=False):
            standard = self.get_page(search='page-')
        self.assertEqual(data, standard)
        self.assertEqual([a['accounts_amount'] for a in data['results']], [2, 1, 0])
        self.assertEqual(data['results'][0]['owner']['username'], self.user.username)
        self.assertEqual(data['results'][0]['nodes_display'], [root.full_value])
        self.assertEqual(data['results'][0]['labels'][0]['value'], 'qa')
        self.assertIsNone(data['results'][1]['owner'])

    def test_projected_relations_do_not_query_per_asset(self) -> None:
        fields = {'id', 'platform', 'owner', 'nodes', 'nodes_display', 'labels', 'protocols', 'directory_services'}
        query = Asset.objects.filter(id__in=[a.id for a in self.assets])
        with CaptureQueriesContext(connection) as first:
            AssetPageSerializer.load_page(query.filter(pk=self.assets[0].pk), fields)
        with self.assertNumQueries(len(first)):
            page = AssetPageSerializer.load_page(query, fields)
        self.assertTrue(all(a.get_deferred_fields() >= {'gathered_info', 'custom_info'} for a in page))
        self.assertIn('password', next(a.owner for a in page if a.owner).get_deferred_fields())

    def test_second_read_excludes_assets_moved_or_deleted_after_pagination(self) -> None:
        original = QuerySetMixin._get_page_again

        def move_and_delete(view: AssetViewSet, page: list[Asset], model: type[Asset]) -> tuple:
            Asset.objects.filter(pk=page[0].pk).update(org_id=str(uuid4()))
            Asset.objects.filter(pk=page[1].pk).delete()
            return original(view, page, model)

        with patch.object(AssetViewSet, '_get_page_again', move_and_delete):
            rows = self.get_page(fields='name')['results']
        self.assertEqual(rows, [{'name': 'page-3'}])

    def test_dynamic_web_type_is_read_again_on_the_next_request(self) -> None:
        platform = Platform.objects.create(name='Dynamic portal', category='web', type='test-portal')
        Asset.objects.filter(pk=self.assets[0].id).update(platform=platform)
        for key in ('test-portal', 'changed-portal'):
            Platform.objects.filter(pk=platform.pk).update(type=key)
            data = self.get_page(fields='type', limit=1)
            self.assertEqual(data['results'][0]['type'], {'value': key, 'label': key})
