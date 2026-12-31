import json
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils.datastructures import MultiValueDict
from rest_framework.test import APIClient

from accounts.models import Account
from assets.models import Asset, Platform, PlatformAutomation, PlatformProtocol, Protocol
from ops.api.job import JobTemplateViewSet
from ops.const import Types
from ops.models import JMSPermedInventory, JobTemplate
from ops.serializers.job import FileSerializer
from orgs.models import Organization
from orgs.utils import tmp_to_org
from perms.models import AssetPermission
from rbac.builtin import BuiltinRole
from rbac.models import SystemRoleBinding
from users.models import User


class JobUploadDuplicatesTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(username=f'upload-user-{uuid.uuid4().hex[:6]}')
        SystemRoleBinding.objects.create(user=self.user, role=BuiltinRole.system_admin.get_role())
        self.job = JobTemplate.objects.create(
            name=f'upload-job-{uuid.uuid4().hex[:6]}',
            type=Types.upload_file,
            args=json.dumps({'dst_path': '/tmp'}),
            creator=self.user,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_get_duplicates_files_detects_same_filename_across_file_objects(self) -> None:
        first = SimpleUploadedFile('report.txt', b'first')
        second = SimpleUploadedFile('report.txt', b'second')
        normalized = SimpleNamespace(name='./report.txt')
        nfc = SimpleUploadedFile('caf\u00e9.txt', b'nfc')
        nfd = SimpleUploadedFile('cafe\u0301.txt', b'nfd')
        unique = SimpleUploadedFile('other.txt', b'other')

        duplicates = JobTemplateViewSet.get_duplicates_files([first, second, normalized, nfc, nfd, unique])
        self.assertEqual(duplicates, [second, normalized, nfd])

    def test_get_duplicates_files_returns_empty_for_unique_filenames(self) -> None:
        files = [
            SimpleUploadedFile('a.txt', b'a'),
            SimpleUploadedFile('b.txt', b'b'),
        ]
        self.assertEqual(JobTemplateViewSet.get_duplicates_files(files), [])

    def test_get_duplicates_files_handles_plain_strings(self) -> None:
        self.assertEqual(
            JobTemplateViewSet.get_duplicates_files(['a.txt', './a.txt', 'b.txt']),
            ['./a.txt'],
        )

    def test_upload_rejects_duplicate_filenames_without_writing_or_running_job(self) -> None:
        file_a = SimpleUploadedFile('dup.txt', b'one')
        file_b = SimpleUploadedFile('dup.txt', b'two')
        with tempfile.TemporaryDirectory() as directory, \
                override_settings(SHARE_DIR=directory), \
                patch.object(JobTemplateViewSet, 'run_job') as run_job:
            response = self.client.post(
                '/api/v1/ops/jobs/upload/',
                data={'job_id': str(self.job.id), 'files': [file_a, file_b]},
                format='multipart',
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn('error', response.json())
            self.assertEqual(list(Path(directory).iterdir()), [])
        run_job.assert_not_called()

    def test_upload_accepts_distinct_multiple_files_and_writes_all_files(self) -> None:
        file_a = SimpleUploadedFile('alpha.txt', b'alpha')
        file_b = SimpleUploadedFile('beta.txt', b'beta')
        with tempfile.TemporaryDirectory() as directory, \
                override_settings(SHARE_DIR=directory), \
                patch.object(JobTemplateViewSet, 'run_job') as run_job:
            response = self.client.post(
                '/api/v1/ops/jobs/upload/',
                data={'job_id': str(self.job.id), 'files': [file_a, file_b]},
                format='multipart',
            )
            self.assertEqual(response.status_code, 201)
            self.job.refresh_from_db()
            args = json.loads(self.job.args)
            self.assertEqual(
                [item['filename'] for item in args['src_path_info']],
                ['alpha.txt', 'beta.txt'],
            )
            upload_dir = Path(directory) / 'job_upload_file' / f"{self.job.id}_{args['upload_id']}"
            self.assertEqual((upload_dir / 'alpha.txt').read_bytes(), b'alpha')
            self.assertEqual((upload_dir / 'beta.txt').read_bytes(), b'beta')
        run_job.assert_called_once()

    def test_upload_rejects_overlong_or_invalid_filenames_in_any_multipart_position(self) -> None:
        cases = (
            ('overlong-first', [SimpleUploadedFile('x' * 130 + '.txt', b'first'), SimpleUploadedFile('ok.txt', b'second')]),
            ('overlong-last', [SimpleUploadedFile('ok.txt', b'first'), SimpleUploadedFile('x' * 130 + '.txt', b'second')]),
            ('utf8-over-255-bytes', [SimpleUploadedFile('中' * 100 + '.txt', b'cjk')]),
            ('whitespace-only', [SimpleUploadedFile('   ', b'ws')]),
            ('whitespace-padded-dotdot', [SimpleUploadedFile(' .. ', b'dots')]),
        )
        for label, files in cases:
            with self.subTest(case=label), \
                    tempfile.TemporaryDirectory() as directory, \
                    override_settings(SHARE_DIR=directory), \
                    patch.object(JobTemplateViewSet, 'run_job') as run_job:
                response = self.client.post(
                    '/api/v1/ops/jobs/upload/',
                    data={'job_id': str(self.job.id), 'files': files},
                    format='multipart',
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn('error', response.json())
                self.assertEqual(list(Path(directory).iterdir()), [])
                run_job.assert_not_called()

    def test_upload_rejects_invalid_filenames_without_raising_500(self) -> None:
        view = JobTemplateViewSet()
        view.get_serializer = FileSerializer
        valid_last = SimpleUploadedFile('ok.txt', b'ok')
        for bad_name in ('', '   ', '.', '..', ' . ', ' .. ', 'sub/file.txt', 'sub\\file.txt', 'bad\x00name.txt', 'bad\nname.txt', 'bad\x1bname.txt'):
            with self.subTest(bad_name=bad_name):
                bad_file = SimpleNamespace(name=bad_name, size=3, chunks=lambda: [b'bad'])
                request = Mock(
                    user=self.user,
                    FILES=MultiValueDict({'files': [bad_file, valid_last]}),
                    data={'job_id': str(self.job.id), 'files': valid_last},
                )
                with tempfile.TemporaryDirectory() as directory, \
                        override_settings(SHARE_DIR=directory), \
                        patch.object(view, 'run_job') as run_job:
                    upload_action = getattr(view, 'upload')
                    response = upload_action(request)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn('error', response.data)
                    self.assertEqual(list(Path(directory).iterdir()), [])
                run_job.assert_not_called()


class ClassifiedHostsTempDirCleanupTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(username=f'ops-classified-{uuid.uuid4().hex[:6]}')
        SystemRoleBinding.objects.create(user=self.user, role=BuiltinRole.system_admin.get_role())
        self.platform = Platform.objects.create(
            name=f'Classified Linux {uuid.uuid4().hex[:6]}', category='host', type='linux',
        )
        PlatformAutomation.objects.update_or_create(
            platform=self.platform, defaults={'ansible_enabled': True},
        )
        PlatformProtocol.objects.create(platform=self.platform, name='ssh', port=22)
        self.asset = Asset.objects.create(
            name='classified-host', address='192.0.2.55', platform=self.platform,
        )
        Protocol.objects.create(asset=self.asset, name='ssh', port=22)
        self.account = Account.objects.create(
            asset=self.asset,
            username='deploy',
            name='deploy',
            secret_type='ssh_key',
            secret='-----BEGIN OPENSSH PRIVATE KEY-----\nTEST\n-----END OPENSSH PRIVATE KEY-----\n',
        )
        self.perm = AssetPermission.objects.create(
            name=f'classified-perm-{uuid.uuid4().hex[:6]}',
            accounts=['@ALL'],
        )
        self.perm.users.add(self.user)
        self.perm.assets.add(self.asset)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_cleans_up_temporary_inventory_directory_and_leaves_project_dir_untouched(self) -> None:
        captured_dirs: list[Path] = []
        original = JMSPermedInventory.get_classified_hosts

        def spy_get_classified_hosts(inv, path):
            captured_dirs.append(Path(path))
            self.assertTrue(Path(path).is_dir())
            result = original(inv, path)
            # Confirm private key files were actually materialized inside tmp_dir before cleanup.
            self.assertTrue(any(Path(path).iterdir()))
            return result

        with tempfile.TemporaryDirectory() as project_dir, \
                override_settings(PROJECT_DIR=project_dir), \
                patch.object(JMSPermedInventory, 'get_classified_hosts', autospec=True, side_effect=spy_get_classified_hosts):
            response = self.client.post(
                '/api/v1/ops/classified-hosts/',
                data={'assets': [str(self.asset.id)], 'nodes': [], 'runas': 'deploy'},
                format='json',
            )

            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(len(payload['runnable']), 1)
            self.assertEqual(payload['error'], [])
            self.assertEqual(len(captured_dirs), 1)
            self.assertFalse(captured_dirs[0].exists())
            self.assertFalse((Path(project_dir) / 'inventory').exists())

    def test_cleans_up_temporary_inventory_directory_on_exception(self) -> None:
        captured_dirs: list[Path] = []

        def failing_get_classified_hosts(inv, tmp_dir: str):
            captured_dirs.append(Path(tmp_dir))
            (Path(tmp_dir) / '.gateway-password-test').write_text('secret\n', encoding='utf-8')
            raise RuntimeError('inventory generation failed')

        with tempfile.TemporaryDirectory() as project_dir, \
                override_settings(PROJECT_DIR=project_dir), \
                patch.object(JMSPermedInventory, 'get_classified_hosts', autospec=True, side_effect=failing_get_classified_hosts):
            with self.assertRaisesRegex(RuntimeError, 'inventory generation failed'):
                self.client.post(
                    '/api/v1/ops/classified-hosts/',
                    data={'assets': [str(self.asset.id)], 'nodes': []},
                    format='json',
                )

            self.assertEqual(len(captured_dirs), 1)
            self.assertFalse(captured_dirs[0].exists())
            self.assertFalse((Path(project_dir) / 'inventory').exists())
