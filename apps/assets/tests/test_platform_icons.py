import hashlib
import base64
import io
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db import transaction
from django.http import StreamingHttpResponse
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import include, path
from PIL import Image, PngImagePlugin
from private_storage.storage.files import PrivateFileSystemStorage
from private_storage.views import PrivateStorageView
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.serializers.account.account import AccountAssetSerializer
from assets.api.platform import AssetPlatformViewSet
from assets.icons import PLATFORM_ICONS, icon_url
from assets.models import Asset, Platform
from assets.serializers.asset.common import AssetSerializer
from assets.serializers.platform import PlatformSerializer
from assets.utils.node_asset_tree import _search_assets
from orgs.models import Organization
from orgs.utils import tmp_to_org
from perms.serializers.user_permission import AssetPermedSerializer
from rbac.models import Permission, Role
from users.models import User

urlpatterns = [path('media/', include('private_storage.urls'))]

@override_settings(STATIC_URL='/jumpserver/static/')
class PlatformIconTests(SimpleTestCase):
    def test_existing_platforms_get_defaults_without_storing_them(self):
        for category, platform_type, icon in (
            ('host', 'linux', 'linux'), ('host', 'windows', 'windows'),
            ('host', 'unix', 'linux'), ('database', 'mysql', 'mysql'),
            ('database', 'oceanbase', 'oceanbase'), ('device', 'huawei', 'huawei'),
            ('device', 'general', 'device'), ('cloud', 'k8s', 'k8s'),
            ('custom', 'unknown', 'custom'), ('unknown', 'unknown', 'custom'),
        ):
            with self.subTest(category=category, platform_type=platform_type):
                platform = Platform(name='Existing platform', category=category, type=platform_type)
                self.assertEqual(platform.icon, '')
                self.assertEqual(platform.icon_url, icon_url(icon))

    def test_builtin_exceptions_do_not_guess_custom_platform_names(self):
        for name, category, platform_type, icon in (
            ('macOS', 'host', 'unix', 'macos'), ('BSD', 'host', 'unix', 'bsd'),
            ('Gateway', 'host', 'linux', 'gateway'),
            ('Vmware-vSphere', 'cloud', 'private', 'vmware'),
        ):
            platform = Platform(name=name, category=category, type=platform_type, internal=True)
            self.assertEqual(platform.icon_url, icon_url(icon))
            platform.internal = False
            self.assertNotEqual(platform.icon_url, icon_url(icon))

    def test_explicit_icon_wins_without_changing_platform_capabilities(self):
        platform = Platform(name='Production', category='host', type='linux', icon='ubuntu')
        asset = Asset(name='Server', platform=platform)
        self.assertEqual(asset.icon_url, icon_url('ubuntu'))
        self.assertEqual((platform.category, platform.type), ('host', 'linux'))
        platform.icon = 'debian'
        self.assertEqual(asset.icon_url, icon_url('debian'))
        platform.icon = ''
        self.assertEqual(asset.icon_url, icon_url('linux'))

    def test_unknown_stored_icon_falls_back(self):
        platform = Platform(name='Existing', type='linux', icon='removed-icon')
        self.assertEqual(platform.icon_url, icon_url('linux'))

    def test_icon_input_is_allowlisted_and_omission_preserves_existing_selection(self):
        platform = Platform(name='Existing', icon='ubuntu')
        for value in ('', 'ubuntu', 'ruijie'):
            serializer = PlatformSerializer(platform, data={'icon': value}, partial=True)
            self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertEqual(serializer.validated_data['icon'], value)
        serializer = PlatformSerializer(platform, data={'comment': 'Updated'}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn('icon', serializer.validated_data)
        field = serializer.fields['icon']
        for value in ('../../file', 'https://example.org/icon.svg', 'javascript:alert(1)', None):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                field.run_validation(value)

    def test_asset_serializers_share_the_platform_property(self):
        platform = Platform(name='Ubuntu', icon='ubuntu')
        asset = Asset(name='Server', platform=platform)
        for serializer_cls in (AssetSerializer, AssetPermedSerializer, AccountAssetSerializer):
            serializer = serializer_cls()
            self.assertIn('icon_url', serializer.Meta.fields)
            self.assertTrue(serializer.fields['icon_url'].read_only)
            self.assertEqual(serializer.fields['icon_url'].get_attribute(asset), platform.icon_url)

    def test_catalog_is_static_and_files_have_content_versions(self):
        request = APIRequestFactory().get('/api/v1/assets/platforms/icons/')
        # This test exercises the catalog without involving RBAC or database reads.
        view = AssetPlatformViewSet.as_view(
            {'get': 'icons'}, permission_classes=[], authentication_classes=[],
        )
        response = view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual({item['value'] for item in response.data}, {'', *PLATFORM_ICONS})
        root = Path(__file__).parents[2] / 'static' / 'img' / 'platforms'
        for key, (_, filename) in PLATFORM_ICONS.items():
            content = (root / filename).read_bytes()
            self.assertIn(hashlib.sha256(content).hexdigest()[:12], filename)
            self.assertTrue(icon_url(key).startswith('/jumpserver/static/img/platforms/'))


class PlatformIconQueryTests(TestCase):
    def test_user_group_field_projection_keeps_icons_out_of_database_fields(self):
        platform = Platform.objects.create(name='Group icon', icon='ubuntu')
        with tmp_to_org(Organization.default()):
            asset = Asset.objects.create(name='Group asset', address='192.0.2.1', platform=platform)
            queryset = Asset.objects.filter(pk=asset.pk).only(*AssetPermedSerializer.Meta.only_fields)
            queryset = AssetPermedSerializer.setup_eager_loading(queryset)
            data = AssetPermedSerializer(queryset, many=True).data
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['icon_url'], platform.icon_url)

    def test_search_returns_icons_in_one_query_without_deferred_platform_reads(self):
        platform = Platform.objects.create(name='Icon search', icon='ubuntu')
        with tmp_to_org(Organization.default()):
            for index in range(3):
                Asset.objects.create(name=f'Icon search {index}', address=f'192.0.2.{index}', platform=platform)
            with self.assertNumQueries(1):
                result = _search_assets('Icon search', limit=10, include_ancestors=False)
        self.assertEqual(len(result['tree']), 3)
        self.assertEqual(
            {node['meta']['data']['icon_url'] for node in result['tree']},
            {platform.icon_url},
        )


class PlatformIconApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='icon-editor')
        role = Role.objects.create(name='Icon editor')
        role.permissions.set(Permission.objects.filter(
            content_type__app_label='assets', codename__in=['add_platform', 'change_platform'],
        ))
        self.user.system_roles.add(role)
        self.platform = Platform.objects.create(name='Icon API', icon='ubuntu')
        self.protocol = self.platform.protocols.create(name='ssh', port=2222, primary=True)

    def request(
        self, method: str, action: str, data: dict | None = None, pk: int | None = None, query: str = '',
    ) -> Response:
        request = getattr(APIRequestFactory(), method)(
            '/api/v1/assets/platforms/' + query, data=data or {}, format='json',
        )
        force_authenticate(request, user=self.user)
        kwargs = {'pk': str(pk)} if pk else {}
        # Direct view calls bypass Django's ATOMIC_REQUESTS wrapper. Keep a
        # rejected request from rolling back the enclosing test transaction.
        with transaction.atomic():
            return AssetPlatformViewSet.as_view({method: action})(request, **kwargs)

    def test_editor_can_load_catalog_and_change_or_clear_icon_without_changing_protocols(self):
        response = self.request('get', 'icons')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('ruijie', {item['value'] for item in response.data})
        for icon in ('debian', ''):
            response = self.request('patch', 'partial_update', {'icon': icon}, self.platform.pk)
            self.assertEqual(response.status_code, 200, response.data)
            self.platform.refresh_from_db()
            self.protocol.refresh_from_db()
            self.assertEqual(self.platform.icon, icon)
            self.assertEqual(response.data['icon_url'], self.platform.icon_url)
            self.assertEqual((self.protocol.port, self.protocol.primary), (2222, True))
            self.assertEqual((self.platform.category, self.platform.type), ('host', 'linux'))

    def test_invalid_icon_and_builtin_update_are_rejected(self):
        response = self.request('patch', 'partial_update', {'icon': 'https://example.org/icon.svg'}, self.platform.pk)
        self.assertEqual(response.status_code, 400, response.data)
        self.platform.refresh_from_db()
        self.assertEqual(self.platform.icon, 'ubuntu')
        self.platform.internal = True
        self.platform.save(update_fields=['internal'])
        response = self.request('patch', 'partial_update', {'icon': 'debian'}, self.platform.pk)
        self.assertEqual(response.status_code, 403, response.data)

    def test_older_platform_payload_preserves_the_selected_icon(self):
        response = self.request('put', 'update', {
            'name': self.platform.name, 'category': 'host', 'type': 'linux',
        }, self.platform.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.platform.refresh_from_db()
        self.assertEqual(self.platform.icon, 'ubuntu')

    def test_clone_inherits_effective_builtin_icon_and_allows_explicit_default(self):
        source = Platform.objects.get(name='macOS', internal=True)
        for name, extra, expected in (
            ('Cloned Mac', {}, 'macos'), ('Cloned default', {'icon': ''}, ''),
        ):
            response = self.request('post', 'create', {
                'name': name, 'category': source.category, 'type': source.type, **extra,
            }, query=f'?clone_from={source.pk}')
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(response.data['icon'], expected)

    def test_viewer_cannot_change_platform_icons(self):
        self.user = User.objects.create(username='icon-viewer')
        self.assertEqual(self.request('get', 'icons').status_code, 403)
        self.assertEqual(self.request('patch', 'partial_update', {'icon': 'debian'}, self.platform.pk).status_code, 403)


@override_settings(ROOT_URLCONF=__name__)
class PlatformIconUploadTests(PlatformIconApiTests):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.storage = PrivateFileSystemStorage(location=temporary.name, base_url='/media/')
        for target, attribute in ((Platform._meta.get_field('icon_file'), 'storage'), (PrivateStorageView, 'storage')):
            patcher = patch.object(target, attribute, self.storage)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def upload_data(size=(512, 256)):
        output = io.BytesIO()
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text('Description', 'Metadata must not be published')
        Image.new('RGB', size, 'red').save(output, format='PNG', pnginfo=metadata)
        return 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode()

    def upload(self):
        response = self.request('patch', 'partial_update', {'icon_upload': self.upload_data()}, self.platform.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.platform.refresh_from_db()
        return response

    def test_upload_is_normalized_and_asset_uses_one_stable_url(self):
        response = self.upload()
        self.assertTrue(self.platform.icon_file.name.startswith('img/platform-icons/'))
        self.assertEqual(response.data['icon_file'], self.platform.icon_url)
        self.assertEqual(response.data['default_icon_url'], icon_url('linux'))
        self.assertNotIn('icon_upload', response.data)
        with self.storage.open(self.platform.icon_file.name) as file, Image.open(file) as image:
            self.assertEqual((image.format, image.size), ('PNG', (256, 128)))
            self.assertNotIn('Description', image.info)
        asset = Asset(name='Test', platform=self.platform)
        self.assertEqual(asset.icon_url, self.platform.icon_url)

    def test_icons_load_without_admin_or_session_and_can_be_cached(self) -> None:
        response = self.upload()
        result = self.client.get(response.data['icon_url'])
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result['Content-Type'], 'image/png')
        self.assertEqual(result['Cache-Control'], 'public, max-age=31536000, immutable')
        self.assertEqual(result['X-Content-Type-Options'], 'nosniff')
        if not isinstance(result, StreamingHttpResponse):
            self.fail('Expected a streaming platform icon response')
        # Consume the stream so the test client closes it inside its request wrapper.
        self.assertTrue(result.getvalue().startswith(b'\x89PNG\r\n\x1a\n'))
        # Reusing the existing public image directory must not expose private application images.
        self.assertEqual(self.client.get('/media/images/private-application.png').status_code, 403)

    def test_old_payload_keeps_upload_and_explicit_reset_or_builtin_replaces_it(self):
        self.upload()
        previous = self.platform.icon_url
        response = self.request('put', 'update', {'name': self.platform.name, 'category': 'host', 'type': 'linux'}, self.platform.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['icon_url'], previous)
        for icon in ('debian', ''):
            response = self.request('patch', 'partial_update', {'icon': icon, 'icon_upload': None}, self.platform.pk)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['icon_file'], '')
            self.assertEqual(response.data['icon_url'], icon_url(icon or 'linux'))

    def test_clone_shares_uploaded_image_without_copying_or_losing_it(self):
        original = self.upload()
        response = self.request('post', 'create', {'name': 'Icon clone', 'category': 'host', 'type': 'linux'}, query=f'?clone_from={self.platform.pk}')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['icon_url'], original.data['icon_url'])
        clone = Platform.objects.get(pk=response.data['id'])
        self.assertEqual(clone.icon_file.name, self.platform.icon_file.name)
        self.platform.delete()
        self.assertTrue(self.storage.exists(clone.icon_file.name))

    def test_invalid_oversized_and_executable_uploads_are_rejected_without_changing_the_icon(self):
        for upload in (
            'data:image/svg+xml;base64,' + base64.b64encode(b'<svg onload="alert(1)"/>').decode(),
            'data:image/png;base64,not-valid-base64!',
            'data:image/png;base64,' + base64.b64encode(b'<script>alert(1)</script>').decode(),
            'data:image/png;base64,' + 'A' * (1400000 + 64),
            self.upload_data((2049, 2049)),
        ):
            response = self.request('patch', 'partial_update', {'icon_upload': upload}, self.platform.pk)
            self.assertEqual(response.status_code, 400)
            self.platform.refresh_from_db()
            self.assertFalse(self.platform.icon_file)
            self.assertEqual(self.platform.icon, 'ubuntu')
