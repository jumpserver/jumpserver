import hashlib
import io
import json
import os
import stat
import tarfile
import tempfile
from collections.abc import Callable
from itertools import chain
from math import isfinite

from django.core.files.storage import default_storage

from common.utils import make_dirs, get_logger
from terminal.models import Session
from terminal.utils.replay_signature import matches_replay_manifest, verify_replay_signature
from .base import BaseStorageHandler, ReplayManifestCached, download_to_file, get_object_storages, is_storage_available
from .jms_storage.base import ObjectStorage

logger = get_logger(__name__)


def get_session_preferred_storage_name(session):
    """
    会话所属终端(组件)配置的录像存储名, 录像大概率上传在该存储上, 优先在其中查找
    terminal 可能已被删除 (on_delete=DO_NOTHING), 取不到时返回 None 表示无优先存储
    """
    try:
        terminal = session.terminal
    except Exception:
        return None
    return terminal.replay_storage if terminal else None


class ReplayStorageHandler(BaseStorageHandler):
    NAME = 'REPLAY'
    manifest_storage: ObjectStorage | None = None

    def get_preferred_storage_name(self):
        return get_session_preferred_storage_name(self.obj)

    def get_file_path(self, **kwargs: ObjectStorage) -> tuple[str | None, str | None]:
        storage = kwargs['storage']
        # 获取外部存储路径名
        session_path = self.obj.find_ok_relative_path_in_storage(storage)
        if not session_path:
            return None, None
        if session_path.endswith('.replay.json'):
            self.manifest_storage = storage

        # 通过外部存储路径名后缀，构造真实的本地存储路径
        return session_path, self.obj.get_local_path_by_relative_path(session_path)

    def find_local(self):
        self.manifest_storage = None
        # 存在外部存储上，所有可能的路径名
        session_paths = self.obj.get_all_possible_relative_path()

        # 存在本地存储上，所有可能的路径名
        local_paths = self.obj.get_all_possible_local_path()

        for _local_path in chain(session_paths, local_paths):
            if default_storage.exists(_local_path):
                url = default_storage.url(_local_path)
                return _local_path, url
        return None, f'{self.NAME} not found.'


class SessionPartReplayStorageHandler(object):
    Name = 'SessionPartReplayStorageHandler'
    INDEX_SCHEMA = 'jumpserver.recording-index'
    INDEX_SCHEMA_VERSION = 1
    INDEX_FILENAME_SUFFIX = '.index.v1.json'
    INDEX_MEDIA_TYPE = 'application/vnd.jumpserver.recording-index+json'
    MAX_SIGNATURE_BYTES = 16 * 1024
    MAX_MANIFEST_BYTES = 16 * 1024 * 1024
    MAX_INDEX_BYTES = 64 * 1024 * 1024
    MAX_INDEX_MANIFEST_BYTES = MAX_MANIFEST_BYTES

    def __init__(self, obj: Session, manifest_storage: ObjectStorage | None = None) -> None:
        self.obj = obj
        self._storages = None
        self.manifest_storage = manifest_storage

    def get_storages(self):
        # 一次下载可能要拉多个分段文件, 存储只构造一次
        if self._storages is None:
            preferred = get_session_preferred_storage_name(self.obj)
            self._storages = get_object_storages(preferred)
        return self._storages

    def find_local_part_file_path(self, part_filename: str) -> tuple[str | None, str]:
        local_path = self.get_local_part_path(part_filename)
        if default_storage.exists(local_path):
            url = default_storage.url(local_path)
            return local_path, url
        return None, '{} not found.'.format(part_filename)

    def download_part_file(
            self, part_filename: str, validator: Callable[[str], None] | None = None,
    ) -> tuple[str | None, str]:
        local_path = self.obj.get_replay_part_file_local_storage_path(part_filename)
        remote_path = self.obj.get_replay_part_file_relative_path(part_filename)

        # 保存到storage的路径
        target_path = os.path.join(default_storage.base_location, local_path)
        target_dir = os.path.dirname(target_path)
        if not os.path.isdir(target_dir):
            make_dirs(target_dir, exist_ok=True)
        # 优先查所属终端配置的存储, 未配置或未命中时再查其他存储, 每个存储只查一次
        storages = self.get_storages()
        if not storages:
            return None, 'Not found {} file, and not remote storage set'.format(part_filename)
        err = None
        for _, storage in storages:
            try:
                if not storage.exists(remote_path):
                    continue
                ok, err = download_to_file(storage, remote_path, target_path, validator)
            except ReplayManifestCached:
                self.manifest_storage = None
                return self.find_local_part_file_path(part_filename)
            except ValueError:
                raise  # A rejected index must not replace a valid cached copy.
            except Exception as exc:
                err = exc
                continue
            if ok:
                if part_filename == f'{self.obj.id}.replay.json':
                    self.manifest_storage = storage
                return local_path, default_storage.url(local_path)
        if err is None:
            unavailable = storages.get_unavailable_names()
            err = 'not found in storages'
            if unavailable:
                err += ', unavailable storages: {}'.format(', '.join(unavailable))
        msg = 'Failed download {} file: {}'.format(part_filename, err)
        logger.error(msg)
        return None, msg

    def get_local_part_path(self, part_filename: str) -> str:
        if (
                not isinstance(part_filename, str)
                or not part_filename
                or part_filename in ('.', '..')
                or os.path.basename(part_filename) != part_filename
                or '/' in part_filename
                or '\\' in part_filename
                or '\x00' in part_filename
        ):
            raise ValueError('invalid replay storage filename: {!r}'.format(part_filename))
        return self.obj.get_replay_part_file_local_storage_path(part_filename)

    def get_part_file_path_url(self, part_filename: str) -> tuple[str | None, str]:
        local_path, url = self.find_local_part_file_path(part_filename)
        if local_path is None:
            local_path, url = self.download_part_file(part_filename)
        return local_path, url

    def _find_manifest_storage(self, original: bytes, signature: str) -> ObjectStorage | None:
        # A cached manifest can come from a fallback store. A matching name
        # alone does not identify the version, even on the preferred backend.
        remote = self.obj.get_relative_path_by_suffix('.replay.json')
        storages = self.get_storages()
        failed = False
        for _, storage in storages:
            try:
                if not storage.exists_strict(remote) or not storage.exists_strict(signature):
                    continue
                with tempfile.TemporaryDirectory() as directory:
                    candidate = os.path.join(directory, 'manifest.json')
                    ok, _ = storage.download(remote, candidate)
                    if ok and self._read_regular_file_bytes(candidate, self.MAX_MANIFEST_BYTES) == original:
                        return storage
                    failed = True
            except Exception:
                failed = True
        if failed or (storages and storages.get_unavailable_names()):
            raise OSError('Replay storage unavailable')
        return None

    @classmethod
    def read_signature_file(cls, path: str) -> bytes:
        return cls._read_regular_file_bytes(path, cls.MAX_SIGNATURE_BYTES)

    @staticmethod
    def _same_file(before: os.stat_result, after: os.stat_result) -> bool:
        return os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns

    def _read_signature(self, manifest_path: str, original: bytes, before: os.stat_result) -> bytes | None:
        # The version marker tells us how to report absence, not whether to look.
        path = os.path.splitext(manifest_path)[0] + '.sig'
        remote = self.obj.get_replay_part_file_relative_path(f'{self.obj.id}.replay.sig')
        storage = self.manifest_storage
        cached = None
        try:
            if storage is None:
                return self.read_signature_file(path)
            # The manifest was downloaded anew. Its old sidecar may have
            # survived a partial cache eviction on a different backend.
            cached = os.lstat(path)
            # A local publication may have completed after backend selection.
            # A matching sidecar is already paired and must not be replaced.
            if matches_replay_manifest(str(self.obj.id), original, self.read_signature_file(path)):
                cached = None
        except FileNotFoundError:
            if storage is None:
                storage = self._find_manifest_storage(original, remote)
        if storage is None:
            return None

        def should_replace() -> bool:
            # Under the session lock, never overwrite a concurrent local upload.
            if not self._same_file(before, os.lstat(manifest_path)):
                raise OSError('Replay manifest changed during signature download')
            try:
                current = os.lstat(path)
            except FileNotFoundError:
                return True
            return cached is not None and self._same_file(cached, current)

        try:
            if self.manifest_storage is not None and not storage.exists_strict(remote):
                if not is_storage_available(storage):
                    raise OSError('Replay storage unavailable')
                return None
            ok, _ = download_to_file(
                storage, remote, path, validator=self.read_signature_file, should_replace=should_replace,
            )
        except ValueError:
            raise
        except Exception as exc:
            raise OSError('Replay signature unavailable') from exc
        if not ok:
            raise OSError('Replay signature unavailable')
        self.manifest_storage = None
        return self.read_signature_file(path)

    def _paired_signature(self, path: str, original: bytes, before: os.stat_result) -> bytes | None:
        signature = self._read_signature(path, original, before)
        # A publication may have replaced the manifest during the signature
        # download. Concurrent cache fills with identical bytes are harmless.
        after = os.lstat(path)
        if not self._same_file(before, after):
            if self._read_regular_file_bytes(path, self.MAX_MANIFEST_BYTES) != original:
                raise OSError('Replay manifest changed during signature lookup')
        return signature

    @staticmethod
    def _finite_float(value: str) -> float:
        number = float(value)
        if not isfinite(number):
            raise ValueError('Non-finite number in replay manifest')
        return number

    @classmethod
    def read_manifest(cls, path: str) -> tuple[bytes, dict]:
        raw = cls._read_regular_file_bytes(path, cls.MAX_MANIFEST_BYTES)
        manifest = json.loads(raw, parse_float=cls._finite_float, parse_constant=cls._finite_float)
        if not isinstance(manifest, dict) or not manifest:
            raise ValueError('Invalid replay manifest')
        return raw, manifest

    def get_playback_manifest(self, local_path: str) -> dict:
        """The player uses the same manifest snapshot that was verified."""
        # Keep a rejected manifest inline and empty. Omitting it would trigger
        # the player's legacy fallback and a second, unbounded JSON download.
        result: dict = {'manifest': {'files': []}}
        try:
            manifest_path = default_storage.path(local_path)
            meta_stat = os.lstat(manifest_path)
            raw, manifest = self.read_manifest(manifest_path)
            # Only return the labels below once the original bytes have been verified.
            fields = ('id', 'type', 'date_start', 'signature_version', 'size_basis')
            result['manifest'] = {
                **{key: manifest[key] for key in fields if key in manifest},
                'files': self._parse_part_files(manifest),
            }
            signature = self._paired_signature(manifest_path, raw, meta_stat)
        except (ValueError, RecursionError):
            return {**result, 'signature': {'status': 'invalid'}}
        except OSError:
            return {**result, 'signature': {'status': 'error'}}

        if signature is None:
            expected = 'signature_version' in manifest
            result['signature'] = {'status': 'missing' if expected else 'unsigned'}
        else:
            verification = verify_replay_signature(
                str(self.obj.id), raw, signature, date_start=self.obj.date_start,
            )
            if verification['status'] == 'verified' and (
                    manifest.get('id') != str(self.obj.id)
                    or type(manifest.get('signature_version')) is not int or manifest['signature_version'] != 1
            ):
                verification = {'status': 'invalid'}
            if verification['status'] == 'verified':
                for field in ('user', 'asset', 'account'):
                    if isinstance(manifest.get(field), str):
                        result['manifest'][field] = manifest[field]
            result['signature'] = verification
        return result

    def _expected_index_filename(self):
        return '{}{}'.format(self.obj.id, self.INDEX_FILENAME_SUFFIX)

    def _parse_index_descriptor(self, meta_data):
        if 'index' not in meta_data:
            return None

        descriptor = meta_data['index']
        if not isinstance(descriptor, dict):
            raise ValueError('replay index descriptor must be an object')

        if meta_data.get('type') != 'mp4':
            raise ValueError('replay index is only supported for mp4 manifests')

        schema = descriptor.get('schema')
        if schema != self.INDEX_SCHEMA:
            raise ValueError('unsupported replay index schema: {!r}'.format(schema))

        schema_version = descriptor.get('schema_version')
        if (
                not isinstance(schema_version, int)
                or isinstance(schema_version, bool)
                or schema_version != self.INDEX_SCHEMA_VERSION
        ):
            raise ValueError(
                'unsupported replay index schema_version: {}'.format(schema_version)
            )

        name = descriptor.get('name')
        expected_name = self._expected_index_filename()
        if (
                not isinstance(name, str)
                or name != expected_name
                or os.path.basename(name) != name
                or '/' in name
                or '\\' in name
        ):
            raise ValueError('invalid replay index filename: {!r}'.format(name))

        size = descriptor.get('size')
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise ValueError('invalid replay index size: {!r}'.format(size))

        media_type = descriptor.get('media_type')
        if media_type != self.INDEX_MEDIA_TYPE:
            raise ValueError('unsupported replay index media_type: {!r}'.format(media_type))

        checksum = descriptor.get('sha256')
        if (
                not isinstance(checksum, str)
                or len(checksum) != 64
                or any(char not in '0123456789abcdefABCDEF' for char in checksum)
        ):
            raise ValueError('invalid replay index sha256')

        return {
            'schema': schema,
            'schema_version': schema_version,
            'name': name,
            'media_type': media_type,
            'size': size,
            'sha256': checksum.lower(),
        }

    def _parse_part_files(self, meta_data: dict, indexed: bool = False) -> list[dict]:
        if 'size_basis' in meta_data and meta_data['size_basis'] != 'stored':
            raise ValueError('Unsupported recording size basis')
        require_size = indexed or 'size_basis' in meta_data
        files = meta_data.get('files', [])
        if not isinstance(files, list):
            raise ValueError('replay files must be an array')

        part_files = []
        seen = set()
        for position, part_file in enumerate(files):
            if not isinstance(part_file, dict):
                raise ValueError('replay file {} must be an object'.format(position))
            filename = part_file.get('name')
            if (
                    not isinstance(filename, str)
                    or not filename
                    or filename in ('.', '..')
                    or os.path.basename(filename) != filename
                    or '/' in filename
                    or '\\' in filename
                    or '\x00' in filename
            ):
                raise ValueError(
                    'invalid replay part filename at position {}: {!r}'.format(
                        position, filename
                    )
                )
            if filename.endswith(('.replay.sig', '.replay.json')):
                raise ValueError('replay metadata cannot be a media part')
            if filename.endswith(self.INDEX_FILENAME_SUFFIX):
                raise ValueError(
                    'replay index must use the top-level index descriptor, not files'
                )
            if filename in seen:
                raise ValueError('duplicate replay part filename: {!r}'.format(filename))
            seen.add(filename)
            declared_size = part_file.get('size')
            if indexed and not filename.lower().endswith('.mp4'):
                raise ValueError(f'indexed replay part must be an mp4 file: {filename!r}')
            if require_size and (type(declared_size) is not int or declared_size <= 0):
                raise ValueError(f'Invalid recording part size for {filename!r}')
            fields = ('track', 'start', 'end', 'duration', 'sha256')
            part_files.append({
                'name': filename, 'size': declared_size,
                **{key: part_file[key] for key in fields if key in part_file},
            })
        if indexed and not part_files:
            raise ValueError('indexed replay manifest must contain at least one mp4 part')
        return part_files

    @staticmethod
    def _verify_index_file(index_path, descriptor):
        path_stat = os.lstat(index_path)
        if not stat.S_ISREG(path_stat.st_mode):
            raise ValueError('replay index is not a regular file')

        digest = hashlib.sha256()
        with open(index_path, 'rb') as index_file:
            file_stat = os.fstat(index_file.fileno())
            if (
                    not stat.S_ISREG(file_stat.st_mode)
                    or path_stat.st_dev != file_stat.st_dev
                    or path_stat.st_ino != file_stat.st_ino
            ):
                raise ValueError('replay index file changed while opening')
            for chunk in iter(lambda: index_file.read(1024 * 1024), b''):
                digest.update(chunk)

        if file_stat.st_size != descriptor['size']:
            raise ValueError(
                'replay index size mismatch: declared {}, actual {}'.format(
                    descriptor['size'], file_stat.st_size
                )
            )
        if digest.hexdigest() != descriptor['sha256']:
            raise ValueError('replay index sha256 mismatch')

    def _add_verified_index(self, archive, index_path, descriptor):
        # Copy into an anonymous snapshot while hashing, then archive that
        # snapshot. The bytes added to the tar therefore cannot change after
        # verification, even if another process modifies the source in place.
        path_stat = os.lstat(index_path)
        if not stat.S_ISREG(path_stat.st_mode):
            raise ValueError('replay index is not a regular file')

        digest = hashlib.sha256()
        with open(index_path, 'rb') as index_file, tempfile.TemporaryFile() as snapshot:
            file_stat = os.fstat(index_file.fileno())
            if (
                    not stat.S_ISREG(file_stat.st_mode)
                    or path_stat.st_dev != file_stat.st_dev
                    or path_stat.st_ino != file_stat.st_ino
            ):
                raise ValueError('replay index file changed while opening')
            for chunk in iter(lambda: index_file.read(1024 * 1024), b''):
                digest.update(chunk)
                snapshot.write(chunk)
            snapshot_size = snapshot.tell()
            if snapshot_size != descriptor['size']:
                raise ValueError(
                    'replay index size mismatch: declared {}, actual {}'.format(
                        descriptor['size'], snapshot_size
                    )
                )
            if digest.hexdigest() != descriptor['sha256']:
                raise ValueError('replay index sha256 mismatch')

            snapshot.seek(0)
            tar_info = tarfile.TarInfo(name=descriptor['name'])
            tar_info.size = snapshot_size
            tar_info.mode = stat.S_IMODE(file_stat.st_mode)
            tar_info.mtime = int(file_stat.st_mtime)
            archive.addfile(tar_info, snapshot)

    @staticmethod
    def _add_regular_file(archive, path, archive_name, expected_size=None):
        path_stat = os.lstat(path)
        if not stat.S_ISREG(path_stat.st_mode):
            raise ValueError('replay part is not a regular file: {!r}'.format(archive_name))
        with open(path, 'rb') as source:
            file_stat = os.fstat(source.fileno())
            if (
                    not stat.S_ISREG(file_stat.st_mode)
                    or path_stat.st_dev != file_stat.st_dev
                    or path_stat.st_ino != file_stat.st_ino
            ):
                raise ValueError(
                    'replay part changed while opening: {!r}'.format(archive_name)
                )
            if expected_size is not None and file_stat.st_size != expected_size:
                raise ValueError(
                    'replay part size mismatch for {!r}: declared {}, actual {}'.format(
                        archive_name, expected_size, file_stat.st_size
                    )
                )
            tar_info = tarfile.TarInfo(name=archive_name)
            tar_info.size = file_stat.st_size
            tar_info.mode = stat.S_IMODE(file_stat.st_mode)
            tar_info.mtime = int(file_stat.st_mtime)
            archive.addfile(tar_info, source)

    def _get_verified_index_path(self, descriptor):
        index_name = descriptor['name']
        index_local_path, _ = self.find_local_part_file_path(index_name)
        local_error = None
        if index_local_path:
            index_path = os.path.join(default_storage.base_location, index_local_path)
            try:
                self._verify_index_file(index_path, descriptor)
                return index_path
            except (OSError, ValueError) as error:
                # A stale or interrupted external-storage download must not
                # poison the canonical local cache forever. Try one verified
                # refresh, while preserving the local error if no remote
                # backend is available.
                local_error = error

        validator = lambda path: self._verify_index_file(path, descriptor)
        index_local_path, url_or_error = self.download_part_file(
            index_name, validator=validator
        )
        if index_local_path:
            return os.path.join(default_storage.base_location, index_local_path)
        if local_error:
            raise local_error
        raise FileNotFoundError('{} not found: {}'.format(index_name, url_or_error))

    @staticmethod
    def _read_regular_file_bytes(path, maximum):
        path_stat = os.lstat(path)
        if not stat.S_ISREG(path_stat.st_mode) or path_stat.st_size > maximum:
            raise ValueError('replay index source is not a bounded regular file')
        with open(path, 'rb') as source:
            file_stat = os.fstat(source.fileno())
            if (
                    not stat.S_ISREG(file_stat.st_mode)
                    or path_stat.st_dev != file_stat.st_dev
                    or path_stat.st_ino != file_stat.st_ino
                    or file_stat.st_size > maximum
            ):
                raise ValueError('invalid replay file size or source changed while opening')
            content = source.read(maximum + 1)
            if len(content) != file_stat.st_size or len(content) > maximum:
                raise ValueError('replay file changed while reading')
            return content

    def get_verified_index_bytes(self):
        """Return the exact sidecar bytes declared by this session's replay manifest."""
        manifest_name = '{}.replay.json'.format(self.obj.id)
        local_path, error = self.get_part_file_path_url(manifest_name)
        if not local_path:
            raise FileNotFoundError('{} not found: {}'.format(manifest_name, error))
        manifest_path = os.path.join(default_storage.base_location, local_path)
        manifest_bytes = self._read_regular_file_bytes(
            manifest_path, self.MAX_INDEX_MANIFEST_BYTES
        )
        manifest = json.loads(manifest_bytes)
        if not isinstance(manifest, dict):
            raise ValueError('replay manifest must be an object')
        descriptor = self._parse_index_descriptor(manifest)
        if descriptor is None:
            raise FileNotFoundError('replay index not declared in manifest')
        if descriptor['size'] > self.MAX_INDEX_BYTES:
            raise ValueError('replay index exceeds maximum response size')
        part_files = self._parse_part_files(manifest, indexed=True)

        try:
            index_path = self._get_verified_index_path(descriptor)
        except FileNotFoundError as exc:
            # A published manifest is the commit pointer for its sidecar.
            # Missing payload after that point is an invalid bundle, unlike
            # a legacy replay whose manifest never declared an index.
            raise ValueError('declared replay index file is missing') from exc
        index_bytes = self._read_regular_file_bytes(index_path, self.MAX_INDEX_BYTES)
        if (
                len(index_bytes) != descriptor['size']
                or hashlib.sha256(index_bytes).hexdigest() != descriptor['sha256']
        ):
            raise ValueError('replay index no longer matches manifest')
        document = json.loads(index_bytes)
        if (
                not isinstance(document, dict)
                or document.get('schema') != self.INDEX_SCHEMA
                or type(document.get('version')) is not int
                or document['version'] != self.INDEX_SCHEMA_VERSION
                or not isinstance(document.get('session'), dict)
                or document['session'].get('id') != str(self.obj.id)
                or not isinstance(document.get('source'), dict)
                or document['source'].get('part_count') != len(part_files)
                or not isinstance(document.get('events'), list)
                or document.get('event_count') != len(document['events'])
        ):
            raise ValueError('invalid replay index document')
        return index_bytes

    @staticmethod
    def _tar_matches_manifest(
            path: str, metadata: dict[str, bytes], index_descriptor: dict | None,
            part_sizes: dict[str, int],
    ) -> bool:
        if not os.path.exists(path):
            return False
        try:
            with tarfile.open(path, 'r') as archive:
                expected_names = [*metadata, *part_sizes]
                if index_descriptor:
                    expected_names.append(index_descriptor['name'])
                members = archive.getmembers()
                if (
                        [member.name for member in members] != expected_names
                        or any(not member.isfile() for member in members)
                ):
                    return False

                for member, content in zip(members, metadata.values()):
                    if member.size != len(content):
                        return False
                    archived = archive.extractfile(member)
                    if archived is None or archived.read() != content:
                        return False
                for member, size in zip(members[len(metadata):], part_sizes.values()):
                    if member.size != size:
                        return False
                if not index_descriptor:
                    return True

                archived_index = archive.extractfile(members[-1])
                if archived_index is None:
                    return False
                digest = hashlib.sha256()
                size = 0
                for chunk in iter(lambda: archived_index.read(1024 * 1024), b''):
                    size += len(chunk)
                    digest.update(chunk)
                return (
                    size == index_descriptor['size']
                    and digest.hexdigest() == index_descriptor['sha256']
                )
        except (KeyError, OSError, tarfile.TarError):
            return False

    @staticmethod
    def part_revision(info: os.stat_result) -> list[int]:
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]

    @classmethod
    def get_part_digest(cls, path: str) -> dict:
        """Hash the stored bytes, including the gzip envelope, even for legacy stream sizes."""
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise ValueError('Invalid recording part')
        before = cls.part_revision(info)
        with open(path, 'rb') as source:
            if cls.part_revision(os.fstat(source.fileno())) != before:
                raise ValueError('Recording part changed while opening')
            digest = hashlib.file_digest(source, 'sha256').hexdigest()
            if cls.part_revision(os.fstat(source.fileno())) != before or cls.part_revision(os.lstat(path)) != before:
                raise ValueError('Recording part changed while reading')
        return {'revision': before, 'sha256': digest}

    @staticmethod
    def get_part_size(
            path: str, file_stat: os.stat_result | None = None, *, legacy_gzip: bool = False,
    ) -> int:
        file_stat = file_stat or os.lstat(path)
        name = os.path.basename(path)
        size = file_stat.st_size
        if not stat.S_ISREG(file_stat.st_mode) or size <= 0:
            raise ValueError(f'Invalid recording part size for {name!r}')
        if legacy_gzip and name.endswith('.part.gz'):
            # Older Lion manifests record uncompressed sizes. The stream ends in
            # ISIZE (the original size modulo 2**32), unlike .part.cast.gz.
            with open(path, 'rb') as source:
                if size < 18 or source.read(2) != b'\x1f\x8b':
                    raise ValueError(f'Invalid compressed replay part: {name!r}')
                source.seek(-4, os.SEEK_END)
                size = int.from_bytes(source.read(4), 'little')
        return size

    def prepare_offline_tar_file(self, meta_local_path: str | None = None) -> str:
        replay_meta_filename = '{}.replay.json'.format(self.obj.id)
        if not meta_local_path:
            meta_local_path, url_or_error = self.get_part_file_path_url(replay_meta_filename)
            if not meta_local_path:
                raise FileNotFoundError(f'{replay_meta_filename} not found: {url_or_error}')
        meta_local_abs_path = default_storage.path(meta_local_path)
        meta_stat = os.lstat(meta_local_abs_path)
        meta_bytes, meta_data = self.read_manifest(meta_local_abs_path)
        metadata = {replay_meta_filename: meta_bytes}
        signature = self._paired_signature(meta_local_abs_path, meta_bytes, meta_stat)
        if signature is not None:
            metadata[f'{self.obj.id}.replay.sig'] = signature
        index_descriptor = self._parse_index_descriptor(meta_data)
        part_files = self._parse_part_files(
            meta_data, indexed=index_descriptor is not None
        )
        signed = signature is not None or 'signature_version' in meta_data
        if signed and not part_files:
            raise ValueError('Signed recording has no media parts')
        check_sizes = signed or index_descriptor is not None or 'size_basis' in meta_data
        part_sizes: dict[str, int] = {}
        part_paths: dict[str, str] = {}
        newest_part_ns = 0
        for part_file in part_files:
            part_filename = part_file['name']
            local_path, url_or_error = self.get_part_file_path_url(part_filename)
            if not local_path:
                raise FileNotFoundError(f'{part_filename} not found: {url_or_error}')
            local_abs_path = os.path.join(default_storage.base_location, local_path)
            local_file_stat = os.lstat(local_abs_path)
            if not stat.S_ISREG(local_file_stat.st_mode):
                raise ValueError(
                    'replay part is not a regular file: {!r}'.format(part_filename)
                )
            # Old Guacamole writers could omit an unknown stream length.
            legacy_gzip = part_filename.endswith('.part.gz') and 'size_basis' not in meta_data
            declared = part_file['size']
            if check_sizes and not (legacy_gzip and declared is None):
                if type(declared) is not int or declared <= 0:
                    raise ValueError(f'Invalid recording part size for {part_filename!r}')
                if legacy_gzip:
                    declared %= 1 << 32
                actual = self.get_part_size(local_abs_path, local_file_stat, legacy_gzip=legacy_gzip)
                if actual != declared:
                    raise ValueError(
                        f'Replay part size mismatch for {part_filename!r}: declared {declared}, actual {actual}'
                    )
            part_sizes[part_filename] = local_file_stat.st_size
            newest_part_ns = max(newest_part_ns, local_file_stat.st_mtime_ns, local_file_stat.st_ctime_ns)
            part_paths[part_filename] = local_abs_path
        dir_path = os.path.dirname(meta_local_abs_path)

        index_local_abs_path = None
        if index_descriptor:
            index_local_abs_path = self._get_verified_index_path(index_descriptor)

        if signed or index_descriptor:
            # Separate snapshots so concurrent downloads never share a stale signature.
            digest = hashlib.sha256(meta_bytes)
            if signature is not None:
                digest.update(b'\0' + signature)
            suffix = 'signed-v1' if signed else 'index-v1'
            offline_filename = f'{self.obj.id}.{suffix}-{digest.hexdigest()}.tar'
        else:
            offline_filename = '{}.tar'.format(self.obj.id)
        offline_filename_abs_path = os.path.join(dir_path, offline_filename)
        if signed or index_descriptor:
            cache_is_valid = (
                os.path.exists(offline_filename_abs_path)
                and os.stat(offline_filename_abs_path).st_mtime_ns >= newest_part_ns
                and self._tar_matches_manifest(offline_filename_abs_path, metadata, index_descriptor, part_sizes)
            )
        else:
            cache_is_valid = os.path.exists(offline_filename_abs_path)
        if not cache_is_valid:
            temporary_fd, temporary_path = tempfile.mkstemp(
                prefix='{}.temporary-'.format(offline_filename), dir=dir_path
            )
            os.close(temporary_fd)
            try:
                with tarfile.open(temporary_path, 'w') as f:
                    for name, content in metadata.items():
                        meta_info = tarfile.TarInfo(name=name)
                        meta_info.size = len(content)
                        meta_info.mode = stat.S_IMODE(meta_stat.st_mode)
                        meta_info.mtime = int(meta_stat.st_mtime)
                        f.addfile(meta_info, io.BytesIO(content))
                    for part_filename in part_paths:
                        self._add_regular_file(
                            f, part_paths[part_filename], part_filename,
                            part_sizes[part_filename],
                        )
                    if index_descriptor:
                        self._add_verified_index(f, index_local_abs_path, index_descriptor)
                os.chmod(temporary_path, 0o644)
                os.replace(temporary_path, offline_filename_abs_path)
            finally:
                if os.path.exists(temporary_path):
                    os.remove(temporary_path)
        return offline_filename_abs_path
