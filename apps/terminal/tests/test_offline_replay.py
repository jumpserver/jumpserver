import json
import stat
import tarfile
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from terminal.api.session.session import SessionViewSet


class PrepareOfflineFileTests(SimpleTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.session = SimpleNamespace(id=uuid.uuid4())
        self.replay_rel = 'replay/sample.cast.gz'
        self.replay_path = self.root / self.replay_rel
        self.replay_path.parent.mkdir(parents=True, exist_ok=True)
        self.replay_path.write_bytes(b'replay-payload-v1')

    def _read_tar_member(self, archive: tarfile.TarFile, name: str) -> bytes:
        extracted = archive.extractfile(name)
        if extracted is None:
            self.fail(f'missing tar member {name}')
        return extracted.read()

    def _prepare(self, metadata=None):
        payload = metadata if metadata is not None else {'id': str(self.session.id), 'account': 'root'}
        with (
            patch('terminal.api.session.session.default_storage.path', return_value=str(self.replay_path)),
            patch('terminal.api.session.session.serializers.SessionDisplaySerializer') as serializer_cls,
            patch('terminal.api.session.session.close_idle_db_connections') as close_db,
        ):
            serializer_cls.return_value.data = payload
            offline_path = SessionViewSet.prepare_offline_file(self.session, self.replay_rel)
        close_db.assert_called_once()
        return Path(offline_path)

    def test_packs_replay_and_metadata_atomically_without_sidecar_json(self):
        offline_path = self._prepare()

        self.assertEqual(offline_path, self.replay_path.parent / f'{self.session.id}.tar')
        self.assertEqual(stat.S_IMODE(offline_path.stat().st_mode), 0o644)
        self.assertFalse((self.replay_path.parent / f'{self.session.id}.json').exists())
        self.assertEqual(
            [p.name for p in self.replay_path.parent.iterdir() if '.temporary-' in p.name],
            [],
        )

        with tarfile.open(offline_path, 'r') as archive:
            self.assertEqual(
                self._read_tar_member(archive, 'sample.cast.gz'),
                b'replay-payload-v1',
            )
            meta_member = archive.getmember(f'{self.session.id}.json')
            self.assertEqual(meta_member.mode, 0o644)
            metadata = json.loads(self._read_tar_member(archive, meta_member.name).decode('utf-8'))
            self.assertEqual(metadata, {'id': str(self.session.id), 'account': 'root'})

    def test_failure_removes_temporary_file_and_preserves_existing_archive(self):
        offline_path = self.replay_path.parent / f'{self.session.id}.tar'
        offline_path.write_bytes(b'existing-valid-archive')

        with (
            patch('terminal.api.session.session.default_storage.path', return_value=str(self.replay_path)),
            patch('terminal.api.session.session.serializers.SessionDisplaySerializer') as serializer_cls,
            patch('terminal.api.session.session.close_idle_db_connections'),
            patch('terminal.api.session.session.tarfile.TarFile.add', side_effect=OSError('disk full')),
        ):
            serializer_cls.return_value.data = {'id': str(self.session.id)}
            with self.assertRaises(OSError):
                SessionViewSet.prepare_offline_file(self.session, self.replay_rel)

        self.assertEqual(offline_path.read_bytes(), b'existing-valid-archive')
        self.assertEqual(
            [p.name for p in self.replay_path.parent.iterdir() if '.temporary-' in p.name],
            [],
        )

    def test_atomic_replace_preserves_inflight_reader_on_previous_inode(self):
        offline_path = self._prepare({'id': str(self.session.id), 'version': 1})
        first_inode = offline_path.stat().st_ino

        with open(offline_path, 'rb') as inflight_reader:
            self.replay_path.write_bytes(b'replay-payload-v2')
            replaced_path = self._prepare({'id': str(self.session.id), 'version': 2})
            self.assertEqual(replaced_path, offline_path)
            self.assertNotEqual(offline_path.stat().st_ino, first_inode)

            # In-flight reader on previous inode must still see the intact first archive.
            with tarfile.open(fileobj=inflight_reader, mode='r') as old_archive:
                self.assertEqual(self._read_tar_member(old_archive, 'sample.cast.gz'), b'replay-payload-v1')
                old_meta = json.loads(self._read_tar_member(old_archive, f'{self.session.id}.json').decode('utf-8'))
                self.assertEqual(old_meta['version'], 1)

        with tarfile.open(offline_path, 'r') as new_archive:
            self.assertEqual(self._read_tar_member(new_archive, 'sample.cast.gz'), b'replay-payload-v2')
            new_meta = json.loads(self._read_tar_member(new_archive, f'{self.session.id}.json').decode('utf-8'))
            self.assertEqual(new_meta['version'], 2)
