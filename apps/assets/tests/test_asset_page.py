from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase
from django.utils.translation import override
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Account
from assets.api.asset.asset import AssetViewSet
from assets.models import Asset, DirectoryService, Node, Platform, Protocol
from assets.serializers.asset.common import AssetSerializer
from assets.serializers.asset.page import AssetPageSerializer
from common.api.mixin import QuerySetMixin
from common.drf.metadata import SimpleMetadataWithFilters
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

    def test_extra_addresses_are_searchable_and_do_not_replace_the_connection_address(self) -> None:
        asset = self.assets[0]
        self.assertEqual(asset.extra_addresses, {})
        addresses = {
            '203.0.113.4': 'eip', '2001:db8::1': 'public_ip', '203.0.113.5': 'public_ip',
            '192.0.2.5': 'vip', '10.0.0.1': 'private_ip', '2001:db8::2': 'normal',
            'db.example.org': 'domain', '服务器.example.org': 'domain',
        }
        serializer = AssetSerializer(asset, data={'extra_addresses': addresses}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        asset.refresh_from_db()
        self.assertEqual(asset.extra_addresses, addresses)
        self.assertEqual(asset.address, '192.0.2.1')
        for term in (*addresses, asset.address, '203.0.113', 'DB.EXAMPLE.ORG'):
            with self.subTest(term=term):
                rows = self.get_page(search=term, fields='address,extra_addresses')['results']
                self.assertEqual(rows, [{'address': asset.address, 'extra_addresses': addresses}])

        for kind in set(addresses.values()):
            with self.subTest(kind=kind):
                self.assertEqual(self.get_page(search=kind)['count'], 0)

        serializer = AssetSerializer(asset, data={'extra_addresses': {}}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.assertEqual(self.get_page(search='203.0.113')['count'], 0)

    def test_search_menu_exposes_primary_and_extra_address_filters(self) -> None:
        with override('en'):
            fields = SimpleMetadataWithFilters.get_filters_metadata(AssetViewSet(), {})
        self.assertEqual(fields['address']['label'], 'Primary address')
        extra = fields['extra_addresses']
        self.assertEqual(extra['label'], 'Secondary addresses')
        self.assertEqual(extra['operators'], ['icontains', 'icontains_any', 'exact', 'in'])
        self.assertEqual(extra['exact_param'], 'extra_addresses__exact')
        self.assertTrue(extra['custom'])
        self.assertNotIn('extra_addresses__exact', fields)

    def test_extra_address_filter_matches_only_address_keys(self) -> None:
        first, second, third = self.assets
        Asset.objects.filter(pk=first.pk).update(extra_addresses={
            'web.example.org': 'domain', '203.0.113.40': 'eip', '2001:db8::1': 'normal',
        })
        Asset.objects.filter(pk=second.pk).update(extra_addresses={'203.0.113.4': 'public_ip'})
        Asset.objects.filter(pk=third.pk).update(address='web.example.org', comment='203.0.113.4')
        for params, expected in (
            ({'search': '2001:0db8::1'}, [first]),
            ({'search': 'web.example.org'}, [first, third]),
            ({'search': 'domain|page-2'}, [second]),
            ({'search__icontains_all': 'page-1,2001:0db8::1'}, [first]),
            ({'search__icontains_any': 'domain,page-2'}, [second]),
            ({'extra_addresses': '2001:0db8::1'}, [first]),
            ({'extra_addresses': 'WEB.EXAMPLE'}, [first]),
            ({'extra_addresses': '203.0.113.4'}, [first, second]),
            ({'extra_addresses': 'domain'}, []),
            ({'extra_addresses': 'web.example.org,203.0.113.4'}, [first, second]),
            ({'extra_addresses': 'web.*'}, []),
            ({'extra_addresses__exact': 'WEB.EXAMPLE.ORG'}, [first]),
            ({'extra_addresses__exact': '203.0.113.4'}, [second]),
            ({'extra_addresses__exact': '2001:0db8::1,203.0.113.4'}, [first, second]),
            ({'extra_addresses__exact': 'web.example'}, []),
            ({'address': 'web.example.org'}, [third]),
        ):
            with self.subTest(params=params):
                rows = self.get_page(fields='name', **params)['results']
                self.assertEqual(rows, [{'name': asset.name} for asset in expected])

    def test_extra_address_types_default_to_normal(self) -> None:
        asset = self.assets[0]
        addresses = {
            '192.0.2.4': None, '192.0.2.5': '', '192.0.2.6': ' ', '192.0.2.7': 'custom',
            '192.0.2.8': 'EIP', '192.0.2.9': {}, '192.0.2.10': 42, '2001:db8::1': 'vip',
        }
        expected = {ip: 'normal' for ip in addresses}
        expected['2001:db8::1'] = 'vip'
        asset.extra_addresses = addresses
        self.assertEqual(AssetSerializer(asset).data['extra_addresses'], expected)
        serializer = AssetSerializer(asset, data={'extra_addresses': addresses}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        asset.refresh_from_db()
        self.assertEqual(asset.extra_addresses, expected)

    def test_extra_hostnames_are_case_insensitive_and_keep_the_type_fallback(self) -> None:
        value = {'DB.Example.org': 'domain', 'Server_01': None, 'other.example.org': 'other'}
        serializer = AssetSerializer(self.assets[0], data={'extra_addresses': value}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data['extra_addresses'], {
            'db.example.org': 'domain', 'server_01': 'normal', 'other.example.org': 'normal',
        })

    def test_invalid_extra_addresses_are_rejected(self) -> None:
        for value in (
            ['192.0.2.4'], {'host..example.org': None}, {'192.0.2.4/24': 'unknown'},
            {'2001:db8::1': '', '2001:db8::01': 'vip'}, {'fe80::1%en0': 'normal'},
            {'DB.example.org': 'domain', 'db.EXAMPLE.org': 'normal'}, {'999.1.1.1': 'normal'},
            {'https://db.example.org': 'domain'}, {'db.example.org:3306': 'domain'},
            {'db.example.org/path': 'domain'}, {'': 'normal'},
        ):
            with self.subTest(value=value):
                serializer = AssetSerializer(self.assets[0], data={'extra_addresses': value}, partial=True)
                self.assertFalse(serializer.is_valid())
                self.assertIn('extra_addresses', serializer.errors)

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
