from unittest.mock import patch
from uuid import uuid4

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from assets.models import Asset, Database, Host, Platform
from labels.models import Label, LabeledResource
from orgs.models import Organization
from orgs.utils import tmp_to_org
from users.models import User


@override_settings(
    MIDDLEWARE=['orgs.middleware.OrgMiddleware'],
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class LabelBindingTests(APITestCase):
    bindings_url = '/api/v1/labels/labeled-resources/'

    def setUp(self) -> None:
        org = Organization.default()
        other_org, = Organization.objects.bulk_create([Organization(name='Other label tests')])
        self.addCleanup(Organization.expire_orgs_mapping)
        self.enterContext(tmp_to_org(org))
        self.client.force_authenticate(User(username='label-admin', is_superuser=True))
        self.client.credentials(HTTP_X_JMS_ORG=str(org.pk))

        self.label = Label.objects.create(name='env', value='qa')
        self.platform = Platform.objects.create(name='Label test')
        assets = Asset.objects.bulk_create([
            Asset(name=f'server-{i}', address=f'192.0.2.{i}', platform=self.platform, is_active=False)
            for i in (1, 2)
        ])
        self.first, self.second = (str(asset.pk) for asset in assets)
        with tmp_to_org(other_org):
            foreign, = Asset.objects.bulk_create([
                Asset(name='foreign', address='192.0.2.3', platform=self.platform, is_active=False),
            ])
            self.foreign = str(foreign.pk)
        self.res_type = ContentType.objects.get_for_model(Asset)
        self.url = f'/api/v1/labels/labels/{self.label.pk}/resource-types/{self.res_type.pk}/resources/'
        self.binding = LabeledResource.objects.create(
            label=self.label, res_type=self.res_type, res_id=self.first,
        )
        self.binding_url = f'{self.bindings_url}{self.binding.pk}/'

    def assert_bound(self, *ids: str) -> None:
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertCountEqual([item['id'] for item in response.json()], ids)

    def authenticate_with(self, *permissions: str) -> None:
        user = User(username='label-operator', is_superuser=False)
        self.enterContext(patch.object(user, 'get_all_permissions', return_value=list(permissions)))
        self.client.force_authenticate(user)

    def test_collection_uses_resource_model_permissions(self) -> None:
        data = {'res_ids': [self.second]}
        self.authenticate_with('assets.view_asset', 'labels.change_labeledresource')
        self.assert_bound(self.first)
        self.assertEqual(self.client.put(self.url, data, format='json').status_code, 403)
        self.assert_bound(self.first)
        self.authenticate_with('assets.change_asset')
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.put(self.url, data, format='json').status_code, 200)
        self.authenticate_with('assets.view_asset')
        self.assert_bound(self.second)

    def test_unbinding_requires_binding_delete_permission(self) -> None:
        self.authenticate_with('assets.change_asset', 'assets.delete_asset', 'labels.change_labeledresource')
        for url in (f'{self.url}{self.first}/', self.binding_url, f'{self.bindings_url}?ids={self.binding.pk}'):
            with self.subTest(url=url):
                self.assertEqual(self.client.delete(url).status_code, 403)
        self.assertTrue(LabeledResource.objects.filter(pk=self.binding.pk).exists())
        self.authenticate_with('labels.delete_labeledresource')
        self.assertEqual(self.client.delete(f'{self.url}{self.first}/').status_code, 204)
        self.assertTrue(Asset.objects.filter(pk=self.first).exists())

    def test_put_preview_still_parses_resource_ids(self) -> None:
        response = self.client.put(f'{self.url}render-to-json/', f'id\n{self.first}\n', content_type='text/csv')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data'], [{'id': self.first}])

    def test_collection_metadata_requires_res_ids_on_put(self) -> None:
        response = self.client.options(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        actions = response.json()['actions']
        self.assertTrue(actions['PUT']['res_ids']['required'])
        self.assertNotIn('POST', actions)

    @override_settings(DEFAULT_PAGE_SIZE=1)
    def test_put_replaces_bindings_and_explicit_empty_list_clears_them(self) -> None:
        for ids in ([self.first, self.second], [self.second], [], [self.first]):
            with self.subTest(ids=ids):
                response = self.client.put(self.url, {'res_ids': ids}, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json(), {'total': len(ids)})
                self.assert_bound(*ids)

    def test_asset_label_edits_preserve_unchanged_bindings(self) -> None:
        url = f'/api/v1/assets/assets/{self.first}/'
        owner = Label.objects.create(name='owner', value='ops')
        links = LabeledResource.objects.filter(res_type=self.res_type, res_id=self.first)
        labels = [{'id': str(self.label.pk)}, {'id': str(owner.pk)}]
        response = self.client.patch(url, {'labels': labels}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(links.get(label=self.label).pk, self.binding.pk)
        owner_pk = links.get(label=owner).pk

        response = self.client.patch(url, {'labels': ['owner:ops', 'env:qa']}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertCountEqual(links.values_list('pk', flat=True), [self.binding.pk, owner_pk])

        response = self.client.patch(url, {'labels': [str(owner.pk)]}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(links.get().pk, owner_pk)
        response = self.client.patch(url, {'labels': [str(self.label.pk), str(owner.pk)]}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotEqual(links.get(label=self.label).pk, self.binding.pk)
        self.assertEqual(links.get(label=owner).pk, owner_pk)

    def test_asset_label_clear_keeps_other_asset_bindings(self) -> None:
        keep = LabeledResource.objects.create(label=self.label, res_type=self.res_type, res_id=self.second)
        url = f'/api/v1/assets/assets/{self.first}/'
        response = self.client.patch(url, {'comment': 'edited'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(LabeledResource.objects.filter(pk=self.binding.pk).exists())
        with patch('labels.mixins.label_bindings_changed.send') as changed:
            response = self.client.patch(url, {'labels': []}, format='json')
        changed.assert_called_once()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(LabeledResource.objects.get(label=self.label).pk, keep.pk)

    def test_bulk_label_edits_keep_bindings_per_asset(self) -> None:
        keep = LabeledResource.objects.create(label=self.label, res_type=self.res_type, res_id=self.second)
        data = [
            {'id': self.first, 'labels': ['env:qa', 'owner:ops']},
            {'id': self.second, 'labels': ['env:qa']},
        ]
        response = self.client.patch('/api/v1/assets/assets/', data, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertCountEqual(
            LabeledResource.objects.filter(label=self.label).values_list('pk', flat=True),
            [self.binding.pk, keep.pk],
        )
        self.assertEqual(LabeledResource.objects.get(label__name='owner').res_id, self.first)

    def test_integer_resource_keys_are_independent_of_asset_bindings(self) -> None:
        res_type = ContentType.objects.get_for_model(Platform)
        url = f'/api/v1/labels/labels/{self.label.pk}/resource-types/{res_type.pk}/resources/'
        for key in (self.platform.pk, str(self.platform.pk)):
            response = self.client.put(url, {'res_ids': [key]}, format='json')
            self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([r['id'] for r in self.client.get(url).json()], [str(self.platform.pk)])
        self.assert_bound(self.first)

    def test_bound_query_honors_explicit_pagination(self) -> None:
        response = self.client.get(self.url, {'bound': '0'})
        self.assertEqual([r['id'] for r in response.json()], [self.second])
        response = self.client.put(self.url, {'res_ids': [self.first, self.second]}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        page = self.client.get(self.url, {'limit': 1}).json()
        self.assertEqual(page['count'], 2)
        self.assertEqual(len(page['results']), 1)

    def test_invalid_put_preserves_existing_bindings(self) -> None:
        for body in (
            {}, {'res_ids': None}, {'res_ids': self.first}, {'res_ids': [None]}, {'res_ids': [{}]},
            {'res_ids': [self.second, 'bad-uuid']}, {'res_ids': [str(uuid4())]}, {'res_ids': [self.foreign]},
        ):
            with self.subTest(body=body):
                response = self.client.put(self.url, body, format='json')
                self.assertEqual(response.status_code, 400, response.content)
                self.assert_bound(self.first)

    def test_invalid_paths_do_not_modify_bindings(self) -> None:
        for url in (
            self.url.replace(str(self.label.pk), 'invalid'),
            self.url.replace(f'/{self.res_type.pk}/', '/invalid/'),
            self.url.replace(f'/{self.res_type.pk}/', f'/{ContentType.objects.get_for_model(Label).pk}/'),
        ):
            with self.subTest(url=url):
                response = self.client.put(url, {'res_ids': []}, format='json')
                self.assertEqual(response.status_code, 404, response.content)
        self.assert_bound(self.first)

    def test_delete_unbinds_without_deleting_asset_or_label(self) -> None:
        response = self.client.delete(f'{self.url}{self.first}/')
        self.assertEqual(response.status_code, 204, response.content)
        self.assert_bound()
        self.assertTrue(Asset.objects.filter(pk=self.first).exists())
        self.assertTrue(Label.objects.filter(pk=self.label.pk).exists())

    def test_host_delete_clears_asset_labels_before_reimport(self) -> None:
        host = Host.objects.create(name='ecs-test', address='192.0.2.4', platform=self.platform)
        host_id = host.pk
        host.res_labels.create(label=self.label)
        owner = Label.objects.create(name='owner', value='ops')
        host.res_labels.create(label=owner)
        other = LabeledResource.objects.create(
            label=owner, res_type=ContentType.objects.get_for_model(User), res_id=host_id,
        )

        response = self.client.delete(f'/api/v1/assets/hosts/{host_id}/')
        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(Asset.objects.filter(pk=host_id).exists())
        self.assertCountEqual(LabeledResource.objects.all(), [self.binding, other])
        self.assertTrue(Label.objects.filter(pk=owner.pk).exists())
        with tmp_to_org(Organization.default()):
            imported = Host.objects.create(id=host_id, name='ecs-test', address='192.0.2.4', platform=self.platform)
            self.assertFalse(imported.get_labels().exists())

    def test_bulk_host_delete_preserves_other_hosts_with_the_same_label(self) -> None:
        hosts = [
            Host.objects.create(name=f'host-{i}', address=f'192.0.2.{i}', platform=self.platform)
            for i in (4, 5, 6)
        ]
        links = [host.res_labels.create(label=self.label) for host in hosts]
        response = self.client.delete(f'/api/v1/assets/hosts/?ids={hosts[0].pk},{hosts[1].pk}')
        self.assertEqual(response.status_code, 204, response.content)
        self.assertEqual(Host.objects.get().pk, hosts[2].pk)
        self.assertCountEqual(LabeledResource.objects.all(), [self.binding, links[2]])

    def test_subtype_queryset_delete_clears_parent_bindings(self) -> None:
        for i in (4, 5):
            db = Database.objects.create(name=f'db-{i}', address=f'192.0.2.{i}', platform=self.platform)
            db.res_labels.create(label=self.label)
        Database.objects.filter(name__in=['db-4', 'db-5']).delete()
        self.assertCountEqual(LabeledResource.objects.all(), [self.binding])

    def test_applet_host_delete_clears_both_host_and_asset_bindings(self) -> None:
        from terminal.models import AppletHost

        with tmp_to_org(Organization.system()):
            host = AppletHost.objects.create(name='applet', address='192.0.2.4', platform=self.platform)
            host_id = host.pk
            label = Label.objects.create(name='env', value='qa')
            host.res_labels.create(label=label)
            Asset.objects.get(pk=host_id).res_labels.create(label=label)
            host.delete()
            self.assertFalse(LabeledResource.objects.filter(res_id=host_id).exists())

    def test_deleting_only_the_subtype_preserves_parent_bindings(self) -> None:
        host = Host.objects.create(name='keep-parent', address='192.0.2.4', platform=self.platform)
        link = host.res_labels.create(label=self.label)
        host.delete(keep_parents=True)
        self.assertTrue(Asset.objects.filter(pk=link.res_id).exists())
        self.assertTrue(LabeledResource.objects.filter(pk=link.pk).exists())

    def test_binding_detail_allows_patch_read_and_delete_by_binding_id(self) -> None:
        data = {'res_id': self.second, 'resource': 'ignored'}
        response = self.client.patch(self.binding_url, data, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_bound(self.second)
        response = self.client.get(self.binding_url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['res_id'], self.second)
        self.assertEqual(self.client.delete(self.binding_url).status_code, 204)
        self.assert_bound()
        self.assertTrue(Asset.objects.filter(pk=self.second).exists())

    def test_patch_rejects_invalid_foreign_and_already_bound_assets(self) -> None:
        LabeledResource.objects.create(label=self.label, res_type=self.res_type, res_id=self.second)
        for resource_id in ('bad-uuid', self.foreign, self.second):
            with self.subTest(resource_id=resource_id):
                response = self.client.patch(self.binding_url, {'res_id': resource_id}, format='json')
                self.assertEqual(response.status_code, 400, response.content)
        self.assert_bound(self.first, self.second)

    def bind_assets(self, count: int, start: int) -> None:
        with tmp_to_org(Organization.default()):
            assets = Asset.objects.bulk_create([
                Asset(
                    name=f'server-{i}', address=f'192.0.2.{i}', platform=self.platform, is_active=False,
                )
                for i in range(start, start + count)
            ])
            LabeledResource.objects.bulk_create([
                LabeledResource(
                    label=self.label, res_type=self.res_type, res_id=str(asset.pk), org_id=self.label.org_id,
                )
                for asset in assets
            ])

    def capture_binding_queries(self, params: dict[str, str]) -> tuple[dict, int]:
        asset_table = f'FROM {connection.ops.quote_name(Asset._meta.db_table)}'
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.bindings_url, params)
        asset_queries = sum(1 for query in captured.captured_queries if asset_table in query['sql'])
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), asset_queries

    def test_search_without_limit_default_page_size(self) -> None:
        self.client.raise_request_exception = False
        response = self.client.get(self.bindings_url, {'label': str(self.label.pk), 'search': 'server-1'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([row['id'] for row in response.json()], [str(self.binding.pk)])

    def test_search_with_limit(self) -> None:
        response = self.client.get(
            self.bindings_url, {'label': str(self.label.pk), 'search': 'server-1', 'limit': 10},
        )
        self.assertEqual(response.status_code, 200, response.content)
        page = response.json()
        self.assertEqual(page['count'], 1)
        self.assertEqual([row['id'] for row in page['results']], [str(self.binding.pk)])

    @override_settings(DEFAULT_PAGE_SIZE=1)
    def test_search_without_limit_finds_match_beyond_default_page_size(self) -> None:
        later = LabeledResource.objects.create(label=self.label, res_type=self.res_type, res_id=self.second)
        self.client.raise_request_exception = False
        response = self.client.get(self.bindings_url, {'label': str(self.label.pk), 'search': 'server-2'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([row['id'] for row in response.json()], [str(later.pk)])

    def test_whitespace_only_search_skips_resource_scan(self) -> None:
        list_params = {'label': str(self.label.pk), 'limit': '100'}
        search_params = {**list_params, 'search': '   '}
        self.client.get(self.bindings_url, list_params)
        _, list_queries = self.capture_binding_queries(list_params)
        payload, whitespace_queries = self.capture_binding_queries(search_params)
        self.assertEqual(payload['count'], 1)
        self.assertEqual([row['id'] for row in payload['results']], [str(self.binding.pk)])
        self.assertGreater(list_queries, 0)
        self.assertEqual(whitespace_queries, list_queries)

    def test_list_resource_queries_stay_constant_as_bindings_grow(self) -> None:
        params = {'label': str(self.label.pk), 'limit': '100'}
        self.client.get(self.bindings_url, params)
        payload, baseline = self.capture_binding_queries(params)
        self.assertEqual(len(payload['results']), 1)
        self.assertEqual(payload['results'][0]['resource'], 'server-1(192.0.2.1)')
        self.assertGreater(baseline, 0)

        self.bind_assets(10, start=3)
        payload, grown = self.capture_binding_queries(params)
        self.assertEqual(len(payload['results']), 11)
        self.assertEqual(grown, baseline)

    def test_search_resource_queries_stay_constant_as_bindings_grow(self) -> None:
        params = {'label': str(self.label.pk), 'limit': '100', 'search': 'server-'}
        self.client.get(self.bindings_url, params)
        payload, baseline = self.capture_binding_queries(params)
        self.assertEqual(payload['count'], 1)
        self.assertGreater(baseline, 0)

        self.bind_assets(10, start=3)
        payload, grown = self.capture_binding_queries(params)
        self.assertEqual(payload['count'], 11)
        self.assertEqual(grown, baseline)

    def test_list_and_delete_selected_bindings(self) -> None:
        keep = LabeledResource.objects.create(label=self.label, res_type=self.res_type, res_id=self.second)
        response = self.client.get(self.bindings_url, {'label': str(self.label.pk)})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertCountEqual([row['id'] for row in response.json()], [str(self.binding.pk), str(keep.pk)])
        selected = self.client.post(
            '/api/v1/common/resources/cache/', {'resources': [str(self.binding.pk)]}, format='json',
        )
        self.assertEqual(selected.status_code, 200, selected.content)
        spm = selected.json()['spm']
        response = self.client.delete(f'{self.bindings_url}?label={self.label.pk}&spm={spm}')
        self.assertEqual(response.status_code, 204, response.content)
        self.assert_bound(self.second)
        self.assertTrue(Asset.objects.filter(pk=self.first).exists())

    def test_unsupported_writes_return_method_not_allowed(self) -> None:
        detail = f'{self.url}{self.first}/'
        data = {
            'label': {'id': str(self.label.pk)}, 'res_type': {'value': self.res_type.pk},
            'res_id': self.second, 'resource': 'server-2',
        }
        for method, url, body in (
            ('post', self.url, {'id': self.second}),
            ('put', detail, {'id': self.first}),
            ('patch', detail, {'id': self.first}),
            ('post', self.bindings_url, data),
            ('put', self.bindings_url, [data]),
            ('patch', self.bindings_url, [data]),
            ('put', self.binding_url, data),
        ):
            with self.subTest(method=method, url=url):
                response = getattr(self.client, method)(url, body, format='json')
                self.assertEqual(response.status_code, 405, response.content)
        self.assert_bound(self.first)
