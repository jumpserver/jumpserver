import base64
import gzip
import hashlib
import json
import os
import tarfile
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from ftplib import error_perm
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from redis.exceptions import RedisError
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from audits.utils import model_to_dict_for_operate_log
from common.storage.base import ObjectStorages, download_to_file
from common.storage.jms_storage.ftp import FTPStorage
from common.storage.jms_storage.s3 import S3Storage
from common.storage.replay import ReplayStorageHandler, SessionPartReplayStorageHandler
from settings.api.replay_certificate import ReplayCertificateAPI
from settings.models import Setting
from terminal.api.session.session import SessionReplayViewSet, SessionViewSet
from terminal.models import Session
from terminal.tasks import upload_session_replay_file_to_external_storage
from terminal.utils.replay_certificate import (
    certificate_pem, create_ca, decode_certificate, encode_certificate, issue_certificate,
)
from terminal.utils.replay_pki import (
    certificate_settings, component_chain, save_retired_key, signing_pins, signing_request, update_certificate,
)
from terminal.utils.replay_signature import replay_signing_key


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


class ReplaySignatureTests(TestCase):
    def setUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.session = Session(
            date_start=timezone.now(), has_replay=True,
            terminal_id=uuid.uuid4(),
        )
        self.sid = str(self.session.id)
        self.storage = SessionPartReplayStorageHandler(self.session)
        self.path = self.session.get_local_storage_path_by_suffix('.replay.json')
        self.meta = Path(root, 'media', self.path)
        self.meta.parent.mkdir(parents=True)
        self.sig = self.meta.with_suffix('.sig')
        media = self.meta.with_name(f'{self.sid}.0.part.mp4')
        media.write_bytes(b'media')
        self.manifest = {
            'id': self.sid, 'signature_version': 1, 'type': 'mp4',
            'user': 'recorded-user', 'account': 'recorded-account', 'asset': 'recorded-asset',
            'files': [{'name': media.name, 'size': 5, 'track': 'x11', 'start': 42, 'duration': 10}],
        }
        self.meta.write_bytes(json.dumps(self.manifest).encode() + b'\n')
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.enterContext(override_settings(
            MEDIA_ROOT=str(Path(root, 'media')), DATA_DIR=root,
            TERMINAL_HOST_KEY=self.key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            ).decode(),
        ))

    def sign(
            self, key: rsa.RSAPrivateKey, *, terminal_id: str | None = None, session_id: str | None = None,
            chain: list[str] | None = None,
    ) -> None:
        der = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        header: dict[str, object] = {'typ': 'JMS-REPLAY', 'alg': 'PS256', 'kid': hashlib.sha256(der).hexdigest()}
        payload = {
            'version': 1, 'session_id': session_id or self.sid,
            'signed_at': '2026-01-02T03:04:05Z',
            'meta_sha256': hashlib.sha256(self.meta.read_bytes()).hexdigest(), 'public_key': encode(der),
        }
        if terminal_id is not None:
            payload['terminal_id'] = terminal_id
        if chain is not None:
            header['x5c'] = chain
            del payload['public_key']
            payload['signed_at'] = timezone.now().isoformat()
        data = f'{encode(json.dumps(header).encode())}.{encode(json.dumps(payload).encode())}'.encode()
        pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)
        value = key.sign(data, pss, hashes.SHA256())
        self.sig.write_bytes(data + b'.' + encode(value).encode())

    def status(self) -> str:
        return self.storage.get_playback_manifest(self.path)['signature']['status']

    @override_settings(GLOBAL_ORG_DISPLAY_NAME='Original')
    def test_certificate_reissue_preserves_recorded_identity_and_root(self) -> None:
        first = certificate_settings()
        self.assertEqual(first['organization'], 'Original')
        self.assertNotIn('PRIVATE KEY', json.dumps(first))
        self.sign(self.key, chain=component_chain())
        self.assertEqual(self.status(), 'verified')
        update_certificate(fingerprint=str(first['fingerprint']), organization='New')
        second = certificate_settings()
        self.assertEqual(second['root'], first['root'])
        self.assertNotEqual(second['fingerprint'], first['fingerprint'])
        self.assertEqual(second['organization'], 'New')
        current, retired = signing_pins()
        self.assertIsNone(current['retired_at'])
        self.assertEqual(retired['fingerprint'], first['fingerprint'])
        self.assertEqual(retired['retired_at'], second['history'][0]['retired_at'])
        signature = self.storage.get_playback_manifest(self.path)['signature']
        self.assertEqual(signature['issuer'], 'Original')
        self.assertEqual(signature['certificate']['fingerprint'], first['fingerprint'])
        self.meta.write_bytes(self.meta.read_bytes() + b' ')
        self.assertEqual(self.status(), 'modified')
        with self.assertRaises(ValueError):
            update_certificate(fingerprint=str(first['fingerprint']), organization='Stale')

    def test_external_csr_requires_explicit_enrollment_and_matching_key(self) -> None:
        first = certificate_settings()
        csr = x509.load_pem_x509_csr(signing_request('Enterprise').encode())
        self.assertTrue(csr.is_signature_valid)
        self.assertEqual(csr.public_key(), self.key.public_key())
        now = timezone.now()
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        root = create_ca(ca_key, now)

        def chain_for(key: rsa.RSAPrivateKey) -> list[str]:
            spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
            leaf = issue_certificate(root, ca_key, spki, 'Enterprise', now)
            return [encode_certificate(leaf), encode_certificate(root)]

        chain = chain_for(self.key)
        self.sign(self.key, chain=chain)
        self.assertEqual(self.status(), 'untrusted')
        bundle = ''.join(map(certificate_pem, chain))
        for invalid in ('', bundle + 'PRIVATE KEY', ''.join(map(certificate_pem, chain_for(ca_key)))):
            with self.assertRaises(ValueError):
                update_certificate(fingerprint=str(first['fingerprint']), bundle=invalid)
        self.assertEqual(certificate_settings()['fingerprint'], first['fingerprint'])
        update_certificate(fingerprint=str(first['fingerprint']), bundle=bundle)
        self.assertEqual(component_chain(), chain)
        self.assertEqual(self.status(), 'verified')
        current = certificate_settings()
        self.assertEqual(current['source'], 'enterprise')
        update_certificate(fingerprint=current['fingerprint'], bundle=bundle)
        self.assertEqual(certificate_settings(), current)
        # Enterprise renewals are explicit. Expiry blocks new signing but not playback.
        with patch('terminal.utils.replay_pki.timezone.now', return_value=now + timedelta(days=1100)), \
                patch('terminal.utils.replay_pki.logger'):
            self.assertEqual(component_chain(), [])
            self.assertEqual(certificate_settings()['status'], 'expired')
            self.assertEqual(self.status(), 'verified')
        self.sign(self.key, chain=[])
        self.assertEqual(self.status(), 'invalid')

    def test_builtin_renews_without_replacing_root(self) -> None:
        first = certificate_settings()
        with patch('terminal.utils.replay_pki.timezone.now', return_value=timezone.now() + timedelta(days=1080)):
            renewed = certificate_settings()
            self.assertNotEqual(first['fingerprint'], renewed['fingerprint'])
            self.assertEqual(first['root'], renewed['root'])
            self.assertEqual(renewed, certificate_settings())

    def test_validity_is_checked_at_signing_not_playback(self) -> None:
        chain = component_chain()
        leaf = decode_certificate(chain[0])
        self.sign(self.key, chain=chain)
        with patch('terminal.utils.replay_pki.timezone.now', return_value=leaf.not_valid_after_utc + timedelta(days=1)):
            self.assertNotEqual(component_chain(), chain)
            self.assertEqual(self.status(), 'verified')
            self.sign(self.key, chain=chain)
            self.assertEqual(self.status(), 'invalid')
        with patch('terminal.utils.replay_pki.timezone.now', return_value=leaf.not_valid_before_utc - timedelta(days=1)):
            self.sign(self.key, chain=chain)
        self.assertEqual(self.status(), 'invalid')

    def test_builtin_root_rollover_retains_public_trust_for_old_recordings(self) -> None:
        first = certificate_settings()
        chain = component_chain()
        self.sign(self.key, chain=chain)
        after_expiry = decode_certificate(chain[-1]).not_valid_after_utc + timedelta(days=1)
        with patch('terminal.utils.replay_pki.timezone.now', return_value=after_expiry):
            renewed = certificate_settings()
            self.assertNotEqual(renewed['root'], first['root'])
            self.assertEqual(renewed['history'][0]['root'], first['root'])
            self.assertEqual(self.status(), 'verified')
            self.sign(self.key, chain=component_chain())
            self.assertEqual(self.status(), 'verified')

    def test_certificate_rotation_keeps_old_sessions_only(self) -> None:
        first = certificate_settings()
        self.sign(self.key, chain=component_chain())
        retired_at = timezone.now()
        with patch('terminal.utils.replay_pki.timezone.now', return_value=retired_at):
            save_retired_key(self.key.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            ))
        new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with override_settings(TERMINAL_HOST_KEY=new_key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )):
            current = certificate_settings()
            self.assertNotEqual(current['fingerprint'], first['fingerprint'])
            self.assertEqual(current['root'], first['root'])
            self.assertEqual(signing_pins()[1]['retired_at'], retired_at.isoformat())
            self.assertEqual(self.status(), 'verified')
            self.session.date_start = timezone.now() + timedelta(minutes=1)
            self.assertEqual(self.status(), 'untrusted')
            self.sign(new_key, chain=component_chain())
            self.assertEqual(self.status(), 'verified')

    def test_damaged_store_never_silently_replaces_the_root(self) -> None:
        self.sign(self.key, chain=component_chain())
        store = Setting.objects.get(name=Setting.REPLAY_AUTHORITY)
        self.assertTrue(store.encrypted)
        self.assertTrue(store.value)
        self.assertNotIn(component_chain()[0], store.value or '')
        # Setting changes already generate an OperateLog. Keep its diff redacted.
        audit = model_to_dict_for_operate_log(store)
        self.assertTrue(any(field['name'] == 'secret' for field in audit.values()))
        self.assertNotIn(store.value, json.dumps(audit))
        store.refresh_setting()
        self.assertFalse(hasattr(settings, Setting.REPLAY_AUTHORITY))
        with override_settings(SECRET_KEY=uuid.uuid4().hex), patch('terminal.utils.replay_pki.logger'):
            self.assertEqual(component_chain(), [])
            self.assertEqual(self.status(), 'error')
        self.assertEqual(self.status(), 'verified')
        Setting.objects.filter(pk=store.pk).update(value='')
        with self.assertRaises(signing.BadSignature):
            certificate_settings()

    def test_certificate_management_is_restricted(self) -> None:
        response = ReplayCertificateAPI.as_view()(APIRequestFactory().get('/'))
        self.assertIn(response.status_code, (401, 403))

    def cached_part(self, name: str, **query: str) -> SessionReplayViewSet:
        request = APIView().initialize_request(APIRequestFactory().get('/', {'part_filename': name, **query}))
        view = SessionReplayViewSet(request=request, action='retrieve')
        self.enterContext(patch('terminal.api.session.session.get_object_or_404', return_value=self.session))
        prepared = view.retrieve(request, pk=self.session.id)
        cached = {'status': 'ok', 'resp': {'data': prepared.data, 'status': prepared.status_code}}
        self.enterContext(patch.object(view, 'get_cache_data', return_value=cached))
        self.enterContext(patch.object(view, '_record_replay_view'))
        return view

    def test_playback_uses_verified_snapshot_and_flags_tampering(self) -> None:
        self.sign(self.key)
        request = APIView().initialize_request(APIRequestFactory().get('/'))
        with patch('terminal.api.session.session.get_object_or_404', return_value=self.session):
            data = SessionReplayViewSet().retrieve(request, pk=self.session.id).data
        self.assertEqual(data['manifest'], self.manifest)
        self.assertEqual(data['signature']['status'], 'verified')
        self.assertEqual(data['signature']['algorithm'], 'PS256')
        self.meta.write_bytes(self.meta.read_bytes().rstrip())
        self.assertEqual(self.status(), 'modified')
        self.sig.write_bytes(self.sig.read_bytes()[:-5])
        self.assertEqual(self.status(), 'invalid')

    @override_settings(GLOBAL_ORG_DISPLAY_NAME=' Example ', XPACK_LICENSE_IS_VALID=True,
                       XPACK_LICENSE_INFO={'corporation': 'Company'})
    def test_issuer_is_bound_to_the_configured_key(self) -> None:
        self.sign(self.key)
        signature = self.storage.get_playback_manifest(self.path)['signature']
        self.assertEqual(signature['session_id'], self.sid)
        self.assertEqual(signature['issuer'], 'Example')
        self.assertEqual(replay_signing_key(), {'key_id': signature['key_id'], 'issuer': 'Example'})
        with override_settings(GLOBAL_ORG_DISPLAY_NAME=''):
            self.assertEqual(replay_signing_key(), {'key_id': signature['key_id'], 'issuer': 'Company'})
        self.sign(rsa.generate_private_key(public_exponent=65537, key_size=2048))
        self.assertNotIn('issuer', self.storage.get_playback_manifest(self.path)['signature'])

    def test_rejects_nonfinite_and_oversized_payloads(self) -> None:
        self.meta.write_bytes(b'{"files":[],"size":1e500}')
        self.assertEqual(self.status(), 'invalid')
        with self.meta.open('wb') as source:
            source.truncate(self.storage.MAX_MANIFEST_BYTES + 1)
        self.assertEqual(self.storage.get_playback_manifest(self.path), {
            'manifest': {'files': []}, 'signature': {'status': 'invalid'},
        })
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.sig.write_bytes(b'x' * (self.storage.MAX_SIGNATURE_BYTES + 1))
        self.assertEqual(self.status(), 'invalid')

    def test_signed_manifest_must_belong_to_this_session(self) -> None:
        self.manifest['id'] = 'other-session'
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.sign(self.key)
        self.assertEqual(self.status(), 'invalid')

    def test_marker_survives_missing_or_unavailable_signature(self) -> None:
        with patch.object(self.storage, 'get_storages', side_effect=OSError):
            self.assertEqual(self.status(), 'error')
        with patch.object(self.storage, 'get_storages', return_value=[]):
            self.assertEqual(self.status(), 'missing')
            with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
                self.assertNotIn(self.sig.name, archive.getnames())
                member = archive.extractfile(self.meta.name)
                assert member is not None
                self.assertEqual(json.load(member)['signature_version'], 1)

    def offload(self, file: Path) -> None:
        upload_session_replay_file_to_external_storage.run(
            self.sid, self.session.get_replay_part_file_local_storage_path(file.name),
            self.session.get_replay_part_file_relative_path(file.name),
        )

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_offload_waits_for_the_signed_pair_in_either_order(self) -> None:
        self.sign(self.key)
        content = {file: file.read_bytes() for file in (self.meta, self.sig)}
        self.meta.unlink()
        self.sig.unlink()
        task = upload_session_replay_file_to_external_storage
        self.enterContext(patch.object(task, 'delay', task.run))
        for first, last in ((self.meta, self.sig), (self.sig, self.meta)):
            with self.subTest(first=first.suffix), patch('terminal.tasks.server_replay_storage', Mock()) as backend:
                backend.exists_strict.return_value = False
                backend.upload.return_value = (True, None)
                upload = SimpleUploadedFile(first.name, content[first])
                path, err = self.session.save_replay_to_storage_with_version(upload, 5)
                self.assertIsNone(err)
                self.assertEqual(path, self.session.get_replay_part_file_local_storage_path(first.name))
                backend.upload.assert_not_called()
                self.assertEqual((first.parent / '.pending' / first.name).read_bytes(), content[first])
                self.session.save_replay_to_storage_with_version(SimpleUploadedFile(last.name, content[last]), 5)
                self.offload(first)  # A second queued task must be harmless.
                self.assertEqual(
                    [call.args[1] for call in backend.upload.call_args_list],
                    [self.session.get_replay_part_file_relative_path(f.name) for f in (self.sig, self.meta)],
                )
                self.assertFalse(self.meta.exists() or self.sig.exists())

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_reupload_never_pairs_with_cached_files_or_replaces_only_the_signature(self) -> None:
        self.sign(self.key)
        paths = (self.meta, self.sig)
        old = {f.name: f.read_bytes() for f in paths}
        self.meta.write_bytes(self.meta.read_bytes() + b' ')
        self.sign(self.key)
        new = {f.name: f.read_bytes() for f in paths}
        task = upload_session_replay_file_to_external_storage
        self.enterContext(patch.object(task, 'delay', task.run))
        backend = self.enterContext(patch('terminal.tasks.server_replay_storage', Mock()))
        backend.exists.return_value = True
        backend.exists_strict.return_value = True
        remote = dict(old)

        def download(name: str, target: str) -> tuple[bool, None]:
            Path(target).write_bytes(remote[os.path.basename(name)])
            return True, None

        def upload(source: str, name: str) -> tuple[bool, str | None]:
            if failure == 'before' and name.endswith('.json'):
                return False, 'manifest transfer failed'
            remote[os.path.basename(name)] = Path(source).read_bytes()
            if failure == 'signature' and remote[self.sig.name] == new[self.sig.name]:
                return False, 'signature response lost'
            if failure == 'after' and name.endswith('.json'):
                return False, 'manifest response lost'
            return True, None

        backend.download.side_effect = download
        backend.upload.side_effect = upload
        for first, last, failure in (
                (self.meta, self.sig, None), (self.sig, self.meta, None),
                (self.sig, self.meta, 'after'), (self.sig, self.meta, 'before'),
                (self.sig, self.meta, 'signature'),
        ):
            with self.subTest(first=first.suffix, failure=failure):
                fail = failure in ('before', 'signature')
                self.storage = SessionPartReplayStorageHandler(self.session)
                remote.update(old)
                for file in paths:
                    file.write_bytes(old[file.name])
                self.session.save_replay_to_storage_with_version(SimpleUploadedFile(first.name, new[first.name]), 5)
                self.assertEqual(remote, old)
                self.assertEqual(self.status(), 'verified')
                upload_file = SimpleUploadedFile(last.name, new[last.name])
                if fail:
                    with patch.object(task, 'retry', side_effect=OSError) as retry, self.assertRaises(OSError):
                        self.session.save_replay_to_storage_with_version(upload_file, 5)
                else:
                    self.session.save_replay_to_storage_with_version(upload_file, 5)
                self.assertEqual(remote, old if fail else new)
                if fail:
                    self.assertEqual(self.status(), 'verified')
                    for file in paths:
                        file.unlink()
                with patch.object(self.storage, 'get_storages', return_value=[('remote', backend)]):
                    self.storage.get_part_file_path_url(self.meta.name)
                    self.assertEqual(self.status(), 'verified')
                    with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
                        for file in paths:
                            member = archive.extractfile(file.name)
                            assert member is not None
                            self.assertEqual(member.read(), remote[file.name])
                if fail:
                    failure = None
                    task.run(*retry.call_args.kwargs['args'])
                    self.assertEqual(remote, new)

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_playback_cache_refill_cannot_replace_the_upload_source(self) -> None:
        self.sign(self.key)
        paths = (self.meta, self.sig)
        old = {f.name: f.read_bytes() for f in paths}
        self.meta.write_bytes(self.meta.read_bytes() + b' ')
        self.sign(self.key)
        new = {f.name: f.read_bytes() for f in paths}
        for file in paths:
            file.unlink()
        task = upload_session_replay_file_to_external_storage
        self.enterContext(patch.object(task, 'delay', task.run))
        backend = self.enterContext(patch('terminal.tasks.server_replay_storage', Mock()))
        backend.exists.return_value = True
        backend.exists_strict.return_value = True
        ready, resume = Event(), Event()

        remote = self.recording_backend(backend)

        def pause_before_replace(path: str) -> None:
            ready.set()
            self.assertTrue(resume.wait(5))

        with ThreadPoolExecutor(max_workers=1) as pool:
            for delayed in paths:
                ready.clear()
                resume.clear()
                remote.update(old)
                refill = pool.submit(download_to_file, backend, delayed.name, str(delayed), pause_before_replace)
                self.assertTrue(ready.wait(5))
                for file in paths:
                    self.session.save_replay_to_storage_with_version(SimpleUploadedFile(file.name, new[file.name]), 5)
                self.assertEqual(remote, new)
                self.assertFalse(self.meta.exists() or self.sig.exists())
                resume.set()
                self.assertEqual(refill.result(timeout=5), (True, None))
                self.assertEqual(delayed.read_bytes(), new[delayed.name])
                for _ in range(2):
                    self.assert_verified_export(backend, new)

    def assert_verified_export(self, backend: Mock, expected: dict[str, bytes]) -> None:
        self.storage = SessionPartReplayStorageHandler(self.session)
        with patch.object(self.storage, 'get_storages', return_value=[('remote', backend)]):
            self.storage.get_part_file_path_url(self.meta.name)
            self.assertEqual(self.status(), 'verified')
            with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
                for name, content in expected.items():
                    member = archive.extractfile(name)
                    assert member is not None
                    self.assertEqual(member.read(), content)

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_local_io_failure_retries_both_staged_files(self) -> None:
        self.sign(self.key)
        files = {f: f.read_bytes() for f in (self.sig, self.meta)}
        task = upload_session_replay_file_to_external_storage
        self.enterContext(patch.object(task, 'delay', task.run))
        backend = self.enterContext(patch('terminal.tasks.server_replay_storage', Mock()))
        backend.exists_strict.side_effect = [OSError('offline'), False]
        backend.upload.return_value = (True, None)
        for file in files:
            file.unlink()
        self.session.save_replay_to_storage_with_version(SimpleUploadedFile(self.sig.name, files[self.sig]), 5)
        replace = os.replace

        def fail_manifest(src: os.PathLike[str], dst: str) -> None:
            if dst == str(self.meta):
                raise OSError('cannot install playback copy')
            replace(src, dst)

        with patch('terminal.tasks.os.replace', fail_manifest), patch.object(task, 'retry', side_effect=OSError) as retry:
            with self.assertRaises(OSError):
                self.session.save_replay_to_storage_with_version(SimpleUploadedFile(self.meta.name, files[self.meta]), 5)
        backend.upload.assert_not_called()
        for file, data in files.items():
            self.assertEqual((file.parent / '.pending' / file.name).read_bytes(), data)
        task.run(*retry.call_args.kwargs['args'])
        self.assertEqual(backend.upload.call_count, 2)
        self.assertFalse(any((self.meta.parent / '.pending').iterdir()))

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_s3_probe_failure_is_not_a_missing_signature(self) -> None:
        self.sign(self.key)
        task = upload_session_replay_file_to_external_storage
        self.enterContext(patch.object(task, 'delay', task.run))
        backend = object.__new__(S3Storage)
        backend.bucket = 'replay'
        client = Mock()
        backend.client = client
        self.enterContext(patch.object(backend, 'is_available', return_value=True))
        self.enterContext(patch('terminal.tasks.server_replay_storage', backend))
        client.head_object.side_effect = ClientError(
            {'Error': {'Code': 'SlowDown'}, 'ResponseMetadata': {'HTTPStatusCode': 503}}, 'HeadObject',
        )
        self.session.save_replay_to_storage_with_version(SimpleUploadedFile(self.sig.name, self.sig.read_bytes()), 5)
        with patch.object(task, 'retry', side_effect=OSError) as retry, self.assertRaises(OSError):
            self.session.save_replay_to_storage_with_version(SimpleUploadedFile(self.meta.name, self.meta.read_bytes()), 5)
        client.upload_file.assert_not_called()
        client.delete_object.assert_not_called()
        client.head_object.side_effect = ClientError(
            {'Error': {'Code': '404'}, 'ResponseMetadata': {'HTTPStatusCode': 404}}, 'HeadObject',
        )
        task.run(*retry.call_args.kwargs['args'])
        self.assertEqual(client.upload_file.call_count, 2)
        client.delete_object.assert_not_called()

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_metadata_lock_failure_is_retryable(self) -> None:
        with patch('terminal.models.session.session.DistributedLock') as factory:
            lock = factory.return_value
            lock.acquire.side_effect = [False, RedisError()]
            for _ in range(2):
                name, err = self.session.save_replay_to_storage_with_version(SimpleUploadedFile(self.sig.name, b''), 5)
                self.assertIsNone(name)
                self.assertIsInstance(err, BlockingIOError)
            lock.acquire.assert_called_with(timeout=5)
            lock.release.assert_not_called()

    def test_offload_waits_for_matching_session_and_digest(self) -> None:
        with patch('terminal.tasks.server_replay_storage', Mock()) as backend:
            self.sign(self.key, session_id=str(uuid.uuid4()))
            self.offload(self.meta)
            self.sign(self.key)
            self.meta.write_bytes(self.meta.read_bytes() + b' ')
            self.offload(self.sig)
            backend.upload.assert_not_called()
            self.assertTrue(self.meta.exists() and self.sig.exists())

    def test_offload_keeps_playback_and_export_intact_if_manifest_upload_fails(self) -> None:
        self.sign(self.key)
        with patch('terminal.tasks.server_replay_storage', Mock()) as backend:
            backend.exists_strict.return_value = False
            backend.upload.side_effect = [(True, None), (False, 'offline')]
            backend.delete.return_value = (True, None)
            with self.assertRaises(OSError):
                self.offload(self.meta)
            self.assertEqual(backend.upload.call_count, 2)
            backend.delete.assert_called_once_with(self.session.get_replay_part_file_relative_path(self.sig.name))
        self.assertEqual(self.status(), 'verified')
        with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
            self.assertIn(self.sig.name, archive.getnames())

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_failed_rollback_retries_the_complete_local_pair(self) -> None:
        self.sign(self.key)
        task = upload_session_replay_file_to_external_storage
        self.enterContext(patch.object(task, 'delay', task.run))
        backend = self.enterContext(patch('terminal.tasks.server_replay_storage', Mock()))
        backend.exists_strict.return_value = True

        def download(name: str, target: str) -> tuple[bool, None]:
            Path(target).write_bytes(b'{"id":"previous"}' if name.endswith('.json') else b'previous')
            return True, None

        backend.download.side_effect = download
        backend.upload.side_effect = [(True, None), (False, 'offline'), (False, 'rollback failed')]
        self.session.save_replay_to_storage_with_version(SimpleUploadedFile(self.sig.name, self.sig.read_bytes()), 5)
        with patch.object(task, 'retry', side_effect=OSError) as retry, self.assertRaises(OSError):
            self.session.save_replay_to_storage_with_version(SimpleUploadedFile(self.meta.name, self.meta.read_bytes()), 5)
        self.assertEqual(self.status(), 'verified')
        for file in (self.meta, self.sig):
            self.assertEqual((file.parent / '.pending' / file.name).read_bytes(), file.read_bytes())
            file.write_bytes(b'old playback cache')
        backend.upload.side_effect = [(True, None), (True, None)]
        task.run(*retry.call_args.kwargs['args'])
        self.assertEqual(backend.upload.call_count, 5)
        self.assertFalse(self.meta.exists() or self.sig.exists())

    def test_offload_does_not_wait_for_a_signature_on_legacy_recordings(self) -> None:
        self.manifest.pop('signature_version')
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        with patch('terminal.tasks.server_replay_storage', Mock()) as backend:
            backend.exists_strict.return_value = False
            backend.upload.return_value = (True, None)
            self.offload(self.meta)
            backend.upload.assert_called_once()
        self.assertFalse(self.meta.exists())

    @override_settings(SERVER_REPLAY_STORAGE=None)
    def test_legacy_retry_preserves_signed_local_manifest(self) -> None:
        self.sign(self.key)
        original = self.meta.read_bytes()
        self.manifest.pop('signature_version')
        upload = SimpleUploadedFile(self.meta.name, json.dumps(self.manifest).encode())
        path, err = self.session.save_replay_to_storage_with_version(upload, 5)
        self.assertIsNone(path)
        self.assertIsInstance(err, OSError)
        self.assertEqual(self.meta.read_bytes(), original)
        self.assertEqual(self.status(), 'verified')

    def test_legacy_retry_cannot_split_an_incoming_signed_pair(self) -> None:
        self.sign(self.key)
        expected = {f.name: f.read_bytes() for f in (self.meta, self.sig)}
        self.manifest.pop('signature_version')
        legacy = json.dumps(self.manifest).encode()
        for mode in ('local', 'immediate', 'delayed'):
            for first, last in ((self.meta, self.sig), (self.sig, self.meta)):
                with self.subTest(mode=mode, first=first.suffix):
                    self.check_interleaved_upload(mode, first, last, expected, legacy)

    def check_interleaved_upload(
            self, mode: str, first: Path, last: Path, expected: dict[str, bytes], legacy: bytes,
    ) -> None:
        task = upload_session_replay_file_to_external_storage
        config = None if mode == 'local' else {'TYPE': 's3'}
        for file in (first, last):
            file.unlink(missing_ok=True)
        with override_settings(SERVER_REPLAY_STORAGE=config), \
                patch.object(task, 'delay', side_effect=task.run if mode == 'immediate' else None) as enqueue, \
                patch('terminal.tasks.server_replay_storage', Mock()) as backend:
            remote = self.recording_backend(backend)
            backend.exists_strict.return_value = False
            save = self.session.save_replay_to_storage_with_version
            save(SimpleUploadedFile(first.name, expected[first.name]), 5)
            path, err = save(SimpleUploadedFile(self.meta.name, legacy), 5)
            self.assertIsNone(path)
            self.assertIsInstance(err, OSError)
            save(SimpleUploadedFile(last.name, expected[last.name]), 5)
            if mode == 'delayed':
                for call in enqueue.call_args_list:
                    task.run(*call.args)
            if config:
                self.assertEqual(remote, expected)
            backend.exists_strict.return_value = True
            self.assert_verified_export(backend, expected)

    @staticmethod
    def recording_backend(backend: Mock) -> dict[str, bytes]:
        remote: dict[str, bytes] = {}

        def upload(path: str, name: str) -> tuple[bool, None]:
            remote[os.path.basename(name)] = Path(path).read_bytes()
            return True, None

        def download(name: str, path: str) -> tuple[bool, None]:
            Path(path).write_bytes(remote[os.path.basename(name)])
            return True, None

        backend.upload.side_effect = upload
        backend.download.side_effect = download
        return remote

    @override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'})
    def test_delayed_unsigned_replay_cannot_overwrite_signed_pair(self) -> None:
        self.sign(self.key)
        expected = {f.name: f.read_bytes() for f in (self.meta, self.sig)}
        task = upload_session_replay_file_to_external_storage
        self.enterContext(patch.object(task, 'delay', task.run))
        backend = self.enterContext(patch('terminal.tasks.server_replay_storage', Mock()))
        remote = self.recording_backend(backend)
        backend.exists_strict.return_value = False
        self.offload(self.meta)
        self.assertEqual(remote, expected)
        self.manifest.pop('signature_version')
        legacy = json.dumps(self.manifest).encode()
        backend.exists_strict.side_effect = [OSError('storage unavailable'), True]
        with patch.object(task, 'retry', side_effect=OSError) as retry, self.assertRaises(OSError):
            self.session.save_replay_to_storage_with_version(SimpleUploadedFile(self.meta.name, legacy), 5)
        self.assertEqual((self.meta.parent / '.pending' / self.meta.name).read_bytes(), legacy)
        self.assertFalse(self.meta.exists())
        with self.assertLogs('terminal.tasks', level='WARNING'):
            task.run(*retry.call_args.kwargs['args'])
        self.assertEqual(backend.upload.call_count, 2)
        self.assertEqual(remote, expected)
        backend.exists_strict.side_effect = None
        backend.exists_strict.return_value = True
        self.assert_verified_export(backend, expected)

    def test_downloaded_signature_is_verified_and_exported(self) -> None:
        self.sign(self.key)
        signature = self.sig.read_bytes()
        self.sig.unlink()

        def download(remote: str, path: str) -> tuple[bool, None]:
            if remote == self.session.get_replay_part_file_relative_path(self.meta.name):
                Path(path).write_bytes(self.meta.read_bytes())
                return True, None
            self.assertEqual(remote, self.session.get_replay_part_file_relative_path(self.sig.name))
            Path(path).write_bytes(signature)
            return True, None

        backend = Mock()
        backend.exists.return_value = True
        backend.download.side_effect = download
        with patch.object(self.storage, 'get_storages', return_value=[('remote', backend)]):
            self.assertEqual(self.status(), 'verified')
            with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
                self.assertIn(self.sig.name, archive.getnames())
            self.assertEqual(backend.download.call_count, 2)

    def test_ftp_first_transfer_and_legacy_download_before_session_directory_exists(self) -> None:
        ftp = object.__new__(FTPStorage)
        client = Mock()
        ftp.client = client
        stores = ObjectStorages({'ftp': {}})
        self.enterContext(patch.object(stores, '_get_storage', return_value=ftp))
        self.enterContext(patch.object(SessionPartReplayStorageHandler, 'get_storages', return_value=stores))
        self.enterContext(patch('terminal.tasks.server_replay_storage', ftp))
        upload = self.enterContext(patch.object(ftp, 'upload', return_value=(True, None)))
        view = SessionViewSet()
        self.enterContext(patch.object(view, 'get_object', return_value=self.session))
        request = APIView().initialize_request(APIRequestFactory().get('/'))
        raw = self.meta.read_bytes()
        self.manifest.pop('signature_version')
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        missing = error_perm('550 Not available')
        for listing, code in (([missing, []], 200), ([[]], 200), ([missing, [self.sid]], 503)):
            client.nlst.side_effect = listing
            response = SessionViewSet.download(view, request)
            self.assertEqual(response.status_code, code)
            response.close()
        client.nlst.side_effect = [missing, [], missing, []]
        self.offload(self.meta)
        upload.assert_called_once()
        self.meta.write_bytes(raw)
        self.sign(self.key)
        self.offload(self.meta)
        self.assertEqual(upload.call_count, 3)

    def test_s3_read_errors_cannot_produce_an_unsigned_download(self) -> None:
        backend = object.__new__(S3Storage)
        backend.bucket = 'replay'
        client = Mock()
        backend.client = client
        self.enterContext(patch.object(backend, 'is_available', return_value=True))
        stores = ObjectStorages({'remote': {}})
        self.enterContext(patch.object(stores, '_get_storage', return_value=backend))
        self.enterContext(patch.object(SessionPartReplayStorageHandler, 'get_storages', return_value=stores))
        view = SessionViewSet()
        self.enterContext(patch.object(view, 'get_object', return_value=self.session))
        request = APIView().initialize_request(APIRequestFactory().get('/'))
        for code, state in (('SlowDown', 'error'), ('404', 'missing')):
            error = ClientError({'Error': {'Code': code}}, 'HeadObject')
            client.head_object.side_effect = error
            for source in (None, backend):
                self.storage = SessionPartReplayStorageHandler(self.session, source)
                self.assertEqual(self.status(), state)
            if state == 'missing':
                with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
                    self.assertNotIn(self.sig.name, archive.getnames())
                continue
            self.assertEqual(SessionViewSet.download(view, request).status_code, 503)
            client.head_object.side_effect = [True, error]
            self.assertEqual(SessionViewSet.download(view, request).status_code, 503)

    def test_unavailable_manifest_backend_does_not_mean_unsigned(self) -> None:
        self.manifest.pop('signature_version')
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        backend = Mock()
        backend.exists_strict.return_value = False
        backend.is_available.return_value = False
        self.storage.manifest_storage = backend
        self.assertEqual(self.status(), 'error')
        backend.is_available.return_value = True
        self.assertEqual(self.status(), 'unsigned')

        self.storage.manifest_storage = None
        backends = ObjectStorages({'cached': {}})
        with patch.object(self.storage, 'get_storages', return_value=backends), patch.object(
                backends, '_get_storage', return_value=backend,
        ):
            backend.is_available.return_value = False
            self.assertEqual(self.status(), 'error')
            backend.exists_strict.side_effect = OSError
            self.assertEqual(self.status(), 'error')

    def test_publication_between_manifest_and_signature_reads_is_retryable(self) -> None:
        self.sign(self.key)

        def publish(path: str, original: bytes, before: os.stat_result) -> bytes:
            self.meta.write_bytes(self.meta.read_bytes() + b' ')
            self.sign(self.key)
            return self.sig.read_bytes()

        with patch.object(self.storage, '_read_signature', side_effect=publish):
            self.assertEqual(self.status(), 'error')
            with self.assertRaises(OSError):
                self.storage.prepare_offline_tar_file()
        self.assertEqual(self.status(), 'verified')

    def test_remote_signature_cannot_replace_a_concurrent_local_upload(self) -> None:
        self.sign(self.key)
        old = {f: f.read_bytes() for f in (self.meta, self.sig)}
        self.meta.write_bytes(old[self.meta] + b' ')
        self.sign(self.key)
        new = {f: f.read_bytes() for f in (self.meta, self.sig)}
        backend = Mock()

        def download(name: str, target: str) -> tuple[bool, None]:
            Path(target).write_bytes(old[self.sig])
            for file in upload:
                _, err = self.session.save_replay_to_storage_with_version(SimpleUploadedFile(file.name, new[file]), 5)
                self.assertIsNone(err)
            return True, None

        backend.download.side_effect = download
        for upload in ((self.sig,), (self.meta,), (self.sig, self.meta)):
            self.sig.unlink()
            self.meta.write_bytes(old[self.meta])
            self.storage = SessionPartReplayStorageHandler(self.session, backend)
            self.status()
            for file in upload:
                saved = file.parent / '.pending' / file.name if upload == (self.sig,) else file
                self.assertEqual(saved.read_bytes(), new[file])
            if self.sig not in upload:
                self.assertFalse(self.sig.exists())
            for file in new.keys() - set(upload):
                self.session.save_replay_to_storage_with_version(SimpleUploadedFile(file.name, new[file]), 5)
            self.storage = SessionPartReplayStorageHandler(self.session)
            self.assertEqual(self.status(), 'verified')
        # A request that selected the backend before the local replacement
        # may only start looking up its signature after both uploads completed.
        self.recording_backend(backend)[self.sig.name] = old[self.sig]
        self.storage = SessionPartReplayStorageHandler(self.session, backend)
        self.assertEqual(self.status(), 'verified')
        self.assertEqual(self.sig.read_bytes(), new[self.sig])

    @override_settings(SERVER_REPLAY_STORAGE=None)
    def test_local_signature_survives_remote_playback_before_its_manifest(self) -> None:
        backend = Mock()
        self.sign(self.key)
        previous = self.recording_backend(backend)
        previous.update({file.name: file.read_bytes() for file in (self.meta, self.sig)})
        self.meta.write_bytes(self.meta.read_bytes() + b' ')
        self.sign(self.key)
        incoming = {file.name: file.read_bytes() for file in (self.meta, self.sig)}
        self.meta.unlink()
        self.sig.unlink()
        for first, last in ((self.sig, self.meta), (self.meta, self.sig)):
            save = self.session.save_replay_to_storage_with_version
            self.assertIsNone(save(SimpleUploadedFile(first.name, incoming[first.name]), 5)[1])
            self.assert_verified_export(backend, previous)
            self.assertIsNone(save(SimpleUploadedFile(last.name, incoming[last.name]), 5)[1])
            self.assert_verified_export(backend, incoming)
            self.assertFalse(any((self.meta.parent / '.pending').iterdir()))
            previous, incoming = incoming, previous

    @override_settings(SERVER_REPLAY_STORAGE=None)
    def test_failed_local_publication_preserves_both_versions_for_retry(self) -> None:
        self.sign(self.key)
        incoming = {f.name: f.read_bytes() for f in (self.meta, self.sig)}
        self.meta.write_bytes(self.meta.read_bytes() + b' ')
        self.sign(self.key)
        previous = {f.name: f.read_bytes() for f in (self.meta, self.sig)}
        save = self.session.save_replay_to_storage_with_version
        self.assertIsNone(save(SimpleUploadedFile(self.sig.name, incoming[self.sig.name]), 5)[1])
        replace = Path.replace

        def fail_manifest(source: Path, target: Path) -> Path:
            if target == self.meta:
                raise OSError('temporary rename failure')
            return replace(source, target)

        with patch.object(Path, 'replace', fail_manifest):
            _, error = save(SimpleUploadedFile(self.meta.name, incoming[self.meta.name]), 5)
            self.assertIsInstance(error, OSError)
        self.assert_verified_export(Mock(), previous)
        for name, data in incoming.items():
            self.assertEqual((self.meta.parent / '.pending' / name).read_bytes(), data)
        self.assertIsNone(save(SimpleUploadedFile(self.meta.name, incoming[self.meta.name]), 5)[1])
        self.assert_verified_export(Mock(), incoming)

    def test_invalid_download_does_not_replace_cached_signature(self) -> None:
        self.sign(self.key)
        previous = self.sig.read_bytes()
        backend = Mock()
        self.storage.manifest_storage = backend

        def download(name: str, target: str) -> tuple[bool, None]:
            Path(target).write_bytes(b'x' * (self.storage.MAX_SIGNATURE_BYTES + 1))
            return True, None

        backend.download.side_effect = download
        self.assertEqual(self.status(), 'invalid')
        self.assertEqual(self.sig.read_bytes(), previous)

    def test_unknown_signer_is_not_trusted(self) -> None:
        self.sign(rsa.generate_private_key(public_exponent=65537, key_size=2048))
        self.assertEqual(self.status(), 'untrusted')

    def test_remote_manifest_and_signature_stay_on_the_same_backend(self) -> None:
        self.sign(self.key)
        del self.manifest['signature_version']
        remote = {
            self.session.get_replay_part_file_relative_path(self.meta.name): json.dumps(self.manifest).encode(),
            self.session.get_replay_part_file_relative_path(self.sig.name): self.sig.read_bytes(),
        }
        self.meta.unlink()
        self.sig.unlink()
        orphan, source = Mock(), Mock()
        orphan.exists.side_effect = lambda name: name.endswith('.sig')
        source.exists.side_effect = remote.__contains__
        orphan.exists_strict.side_effect = orphan.exists
        source.exists_strict.side_effect = source.exists

        def download(name: str, target: str) -> tuple[bool, None]:
            Path(target).write_bytes(remote[name])
            return True, None

        source.download.side_effect = download
        storages = [('other', orphan), ('recording', source)]
        handler = ReplayStorageHandler(self.session)
        with patch('common.storage.base.get_object_storages', return_value=storages):
            path, _ = handler.get_file_path_url()
            assert path is not None
            parts = SessionPartReplayStorageHandler(self.session, handler.manifest_storage)
            self.assertEqual(parts.get_playback_manifest(path)['signature']['status'], 'modified')
        self.sig.unlink()
        with patch.object(self.storage, 'get_storages', return_value=storages):
            with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
                self.assertIn(self.sig.name, archive.getnames())
        orphan.download.assert_not_called()
        self.assertEqual(self.status(), 'modified')

    def test_cached_manifest_after_backend_fallback_recovers_its_own_signature(self) -> None:
        primary, fallback = Mock(), Mock()
        storages = [('primary', primary), ('fallback', fallback)]
        self.enterContext(patch('common.storage.base.get_object_storages', return_value=storages))
        self.enterContext(patch.object(SessionPartReplayStorageHandler, 'get_storages', return_value=storages))
        metadata = (self.meta, self.sig)
        self.sign(self.key)
        first = self.recording_backend(primary)
        first.update({f.name: f.read_bytes() for f in metadata})
        self.meta.write_bytes(self.meta.read_bytes() + b' ')
        self.sign(self.key)
        second = self.recording_backend(fallback)
        second.update({f.name: f.read_bytes() for f in metadata})
        for backend in (primary, fallback):
            backend.exists.side_effect = lambda name: os.path.basename(name) in first
            backend.exists_strict.side_effect = backend.exists
        for file in metadata:
            file.unlink()

        # All three callers miss the cache. The fallback manifest finishes
        # first while the other two requests still have primary downloads in flight.
        concurrent = ReplayStorageHandler(self.session)
        parts = SessionPartReplayStorageHandler(self.session)
        self.assertIsNone(concurrent.find_local()[0])
        self.assertIsNone(parts.find_local_part_file_path(self.meta.name)[0])
        with patch.object(primary, 'download', return_value=(False, 'offline')):
            handler = ReplayStorageHandler(self.session)
            path, _ = handler.get_file_path_url()
            self.assertEqual(path, self.path)
            self.storage = SessionPartReplayStorageHandler(self.session, handler.manifest_storage)
            with patch.object(fallback, 'download', return_value=(False, 'offline')):
                self.assertEqual(self.status(), 'error')
        self.assertFalse(self.sig.exists())
        self.assertEqual(concurrent.download()[0], self.path)
        self.assertEqual(parts.download_part_file(self.meta.name)[0], self.path)
        self.assertIsNone(concurrent.manifest_storage)
        self.assertIsNone(parts.manifest_storage)
        self.assertEqual(self.meta.read_bytes(), second[self.meta.name])
        for _ in range(2):
            self.storage = SessionPartReplayStorageHandler(self.session)
            self.assertEqual(self.status(), 'verified')
        self.sig.unlink()
        with tarfile.open(SessionPartReplayStorageHandler(self.session).prepare_offline_tar_file()) as archive:
            for name, content in second.items():
                member = archive.extractfile(name)
                assert member is not None
                self.assertEqual(member.read(), content)
        # Evict only the fallback manifest. Re-selecting the primary must
        # also replace the remaining fallback signature.
        for outage in (False, True):
            self.meta.unlink()
            self.sig.write_bytes(second[self.sig.name])
            handler = ReplayStorageHandler(self.session)
            self.assertEqual(handler.get_file_path_url()[0], self.path)
            self.storage = SessionPartReplayStorageHandler(self.session, handler.manifest_storage)
            if outage:
                with patch.object(primary, 'download', return_value=(False, 'offline')):
                    self.assertEqual(self.status(), 'error')
            else:
                self.assertEqual(self.status(), 'verified')
            for _ in range(2):
                self.assert_verified_export(primary, first)

    def test_other_manifest_does_not_break_repeated_unsigned_downloads(self) -> None:
        primary, other = Mock(), Mock()
        stores = ObjectStorages({'primary': {}, 'other': {}})
        self.enterContext(patch.object(stores, '_get_storage', side_effect={'primary': primary, 'other': other}.get))
        self.enterContext(patch('common.storage.base.get_object_storages', return_value=stores))
        self.enterContext(patch.object(SessionPartReplayStorageHandler, 'get_storages', return_value=stores))
        self.sign(self.key)
        signed = self.recording_backend(other)
        signed.update({f.name: f.read_bytes() for f in (self.meta, self.sig)})
        self.manifest.pop('signature_version')
        legacy = self.recording_backend(primary)
        legacy[self.meta.name] = json.dumps(self.manifest).encode()
        for f in (self.meta, self.sig):
            f.unlink()
        primary.exists_strict.side_effect = lambda name: os.path.basename(name) in legacy
        primary.exists.side_effect = primary.exists_strict
        other.exists_strict.side_effect = lambda name: os.path.basename(name) in signed
        view = SessionViewSet()
        self.enterContext(patch.object(view, 'get_object', return_value=self.session))
        request = APIView().initialize_request(APIRequestFactory().get('/'))
        for _ in range(2):
            response = SessionViewSet.download(view, request)
            self.assertEqual(response.status_code, 200)
            response.close()
        self.assertEqual(self.status(), 'unsigned')

    def test_signature_binds_the_session_across_recorders(self) -> None:
        for source in (str(self.session.terminal_id), str(uuid.uuid4()), '', None):
            with self.subTest(terminal_id=source):
                self.sign(self.key, terminal_id=source)
                self.assertEqual(self.status(), 'verified')
        self.sign(self.key, terminal_id=str(self.session.terminal_id), session_id=str(uuid.uuid4()))
        self.assertEqual(self.status(), 'invalid')

    def test_retired_key_only_verifies_existing_sessions(self) -> None:
        self.sign(self.key)
        old_der = self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        save_retired_key(old_der)
        new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with override_settings(TERMINAL_HOST_KEY=new_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
        )):
            self.assertEqual(self.status(), 'verified')
            self.session.date_start = timezone.now() + timedelta(minutes=1)
            self.assertEqual(self.status(), 'untrusted')

    def test_signed_tar_rejects_truncation_and_rebuilds_wrong_member_size(self) -> None:
        self.sign(self.key)
        media = self.meta.with_name(self.manifest['files'][0]['name'])
        view = self.cached_part(media.name)
        self.assertEqual(view.do(view.retrieve, view.request, pk=self.session.id).data['part_size'], 5)
        media.write_bytes(b'x')
        self.assertEqual(view.do(view.retrieve, view.request, pk=self.session.id).data['part_size'], 1)
        with self.assertRaisesRegex(ValueError, 'size mismatch'):
            self.storage.prepare_offline_tar_file()
        media.write_bytes(b'media')
        name = self.storage.prepare_offline_tar_file()
        with tarfile.open(name, 'w') as archive:
            for path in (self.meta, self.sig):
                archive.add(path, arcname=path.name)
            archive.addfile(tarfile.TarInfo(media.name))
        with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
            self.assertEqual(archive.getmember(media.name).size, 5)

    def test_part_digest_is_signed_as_metadata_without_reading_the_media(self) -> None:
        part = self.manifest['files'][0]
        media = self.meta.with_name(part['name'])
        part['sha256'] = hashlib.sha256(media.read_bytes()).hexdigest()
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.sign(self.key)
        media.unlink()
        snapshot = self.storage.get_playback_manifest(self.path)
        self.assertEqual(snapshot['manifest']['files'], [part])
        self.assertEqual(snapshot['signature']['status'], 'verified')
        part['sha256'] = '0' * 64
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.assertEqual(self.status(), 'modified')

    def test_unrequested_part_digest_does_not_read_the_media(self) -> None:
        with patch('hashlib.file_digest', side_effect=AssertionError('Unexpected recording digest')):
            view = self.cached_part(self.manifest['files'][0]['name'])
            data = view.do(view.retrieve, view.request, pk=self.session.id).data
        self.assertEqual(data['part_size'], 5)
        self.assertNotIn('part_sha256', data)

    def test_cached_part_detects_equal_length_replacements(self) -> None:
        media = self.meta.with_name(self.manifest['files'][0]['name'])
        original = media.stat()
        view = self.cached_part(media.name, verify_sha256='1')
        with patch('hashlib.file_digest', side_effect=AssertionError('Unchanged part was read twice')):
            data = view.do(view.retrieve, view.request, pk=self.session.id).data
        self.assertNotIn('_part_digest', data)
        self.assertEqual(data['part_sha256'], hashlib.sha256(b'media').hexdigest())
        media.write_bytes(b'video')
        with patch.object(view, 'claim_async_task', return_value=(None, False)) as claim, \
                patch('hashlib.file_digest', side_effect=AssertionError('Digest ran on the request thread')):
            self.assertEqual(view.do(view.retrieve, view.request, pk=self.session.id).data['status'], 'running')
            claim.assert_called_once_with(True)
        view = self.cached_part(media.name, verify_sha256='1')
        changed = view.do(view.retrieve, view.request, pk=self.session.id).data
        self.assertEqual(changed['part_sha256'], hashlib.sha256(b'video').hexdigest())
        other = media.with_suffix('.tmp')
        other.write_bytes(b'other')
        os.utime(other, ns=(original.st_atime_ns, original.st_mtime_ns))
        other.replace(media)
        with patch.object(view, 'claim_async_task', return_value=(None, False)):
            self.assertEqual(view.do(view.retrieve, view.request, pk=self.session.id).data['status'], 'running')
        view = self.cached_part(media.name, verify_sha256='1')
        changed = view.do(view.retrieve, view.request, pk=self.session.id).data
        self.assertEqual(changed['part_size'], data['part_size'])
        self.assertEqual(changed['part_sha256'], hashlib.sha256(b'other').hexdigest())

    def poll_manifest(self) -> dict:
        request = APIView().initialize_request(APIRequestFactory().get(f'/{self.sid}/replay/'))
        view = SessionReplayViewSet(request=request, action='retrieve')
        with patch('common.api.patch.Thread') as worker:
            self.assertEqual(view.do(view.retrieve, request, pk=self.sid).data.get('status'), 'running')
            worker.assert_called_once()
        view.do_in_thread(view.retrieve, request, pk=self.sid)
        poll = SessionReplayViewSet(request=request, action='retrieve')
        return poll.do(poll.retrieve, request, pk=self.sid).data

    def test_polling_without_metadata_revision_returns_unavailable(self) -> None:
        request = APIView().initialize_request(APIRequestFactory().get(f'/{self.sid}/replay/'))
        view = SessionReplayViewSet(request=request, action='retrieve')
        with patch.object(Session, 'replay_metadata_revision', side_effect=OSError):
            self.assertEqual(view.do(view.retrieve, request, pk=self.sid).status_code, 503)

    @override_settings(SERVER_REPLAY_STORAGE=None)
    def test_polling_after_late_signature_and_republication(self) -> None:
        self.enterContext(patch('terminal.api.session.session.get_object_or_404', return_value=self.session))
        self.enterContext(patch.object(SessionReplayViewSet, '_record_replay_view'))
        self.sign(self.key)
        original = {f: f.read_bytes() for f in (self.meta, self.sig)}
        self.manifest['user'] = 'replaced'
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.sign(self.key)
        replacement = {f: f.read_bytes() for f in (self.sig, self.meta)}
        for f in original:
            f.unlink()
        save = self.session.save_replay_to_storage_with_version
        for f, status in ((self.meta, 'missing'), (self.sig, 'verified')):
            self.assertIsNone(save(SimpleUploadedFile(f.name, original[f]), 5)[1])
            self.assertEqual(self.poll_manifest()['signature']['status'], status)
        for f, raw in replacement.items():
            self.assertIsNone(save(SimpleUploadedFile(f.name, raw), 5)[1])
        self.assertEqual(self.poll_manifest()['manifest']['user'], 'replaced')

        # A queued publication changes the same polling version only when it is visible.
        backend = Mock()
        remote = self.recording_backend(backend)
        backend.exists_strict.side_effect = lambda name: os.path.basename(name) in remote
        backend.exists.side_effect = backend.exists_strict
        task = upload_session_replay_file_to_external_storage
        stores = [('external', backend)]
        with override_settings(SERVER_REPLAY_STORAGE={'TYPE': 's3'}), \
                patch('terminal.tasks.server_replay_storage', backend), patch.object(task, 'delay') as queue, \
                patch('common.storage.base.get_object_storages', return_value=stores):
            for f, raw in original.items():
                self.assertIsNone(save(SimpleUploadedFile(f.name, raw), 5)[1])
            self.assertEqual(self.status(), 'verified')
            for call in queue.call_args_list:
                task.run(*call.args)
            self.assertEqual(self.poll_manifest()['manifest']['user'], 'recorded-user')

    def test_polling_offloaded_part_refreshes_once_and_reports_missing(self) -> None:
        media = self.meta.with_name(self.manifest['files'][0]['name'])
        backend = self.enterContext(patch('terminal.tasks.server_replay_storage', Mock()))
        backend.upload.return_value = (True, None)
        storages = ObjectStorages({'test': {}})
        self.enterContext(patch.object(storages, '_get_storage', return_value=backend))
        self.enterContext(patch.object(SessionPartReplayStorageHandler, 'get_storages', return_value=storages))

        def download(name: str, path: str) -> tuple[bool, None]:
            Path(path).write_bytes(b'media')
            return True, None

        backend.download.side_effect = download
        for available in (True, False):
            view = self.cached_part(media.name, verify_sha256='1')
            backend.exists.return_value = available
            self.offload(media)
            self.assertFalse(media.exists())
            with patch('common.api.patch.Thread') as worker:
                for _ in range(2):
                    result = view.do(view.retrieve, view.request, pk=self.session.id)
                    self.assertEqual(result.data['status'], 'running')
                worker.assert_called_once()
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(view.do_in_thread, view.retrieve, view.request, pk=self.session.id).result(timeout=5)
            poll = SessionReplayViewSet(request=view.request, action='retrieve')
            with patch.object(poll, '_record_replay_view'):
                result = poll.do(poll.retrieve, poll.request, pk=self.session.id)
            cache.delete(view.async_cache_key)
            if available:
                self.assertTrue(media.exists())
                self.assertEqual(result.data['part_size'], 5)
                self.assertEqual(result.data['part_sha256'], hashlib.sha256(b'media').hexdigest())
            else:
                self.assertEqual(result.status_code, 404)
                self.assertNotIn('src', result.data)
        backend.download.assert_called_once()

    def test_legacy_guacamole_declares_uncompressed_size(self) -> None:
        name = f'{self.sid}.0.part.gz'
        self.manifest.update(type='guacamole', files=[{'name': name, 'size': 5}])
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.sign(self.key)
        self.meta.with_name(name).write_bytes(gzip.compress(b'media'))
        path = self.storage.prepare_offline_tar_file()
        self.assertEqual(self.storage.prepare_offline_tar_file(), path)
        self.meta.with_name(name).write_bytes(gzip.compress(b'shorter'))
        with self.assertRaisesRegex(ValueError, 'size mismatch'):
            self.storage.prepare_offline_tar_file()

    def test_only_legacy_guacamole_can_omit_the_stream_length(self) -> None:
        name = f'{self.sid}.0.part.gz'
        self.meta.with_name(name).write_bytes(gzip.compress(b'media'))
        self.manifest.update(type='guacamole', files=[{'name': name}])
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.sign(self.key)
        with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
            self.assertIn(name, archive.getnames())
        self.manifest['size_basis'] = 'stored'
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.sign(self.key)
        self.assertEqual(self.status(), 'invalid')
        with self.assertRaisesRegex(ValueError, 'part size'):
            self.storage.prepare_offline_tar_file()

    def test_stored_guacamole_size_is_the_gzip_length(self) -> None:
        self.session.terminal_id = None
        self.session.protocol = 'rdp'
        name = f'{self.sid}.0.part.gz'
        part = self.meta.with_name(name)
        compressed = gzip.compress(b'media')
        part.write_bytes(compressed)
        self.manifest.update(type='guacamole', size_basis='stored', files=[{'name': name, 'size': len(compressed)}])
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.sign(self.key)
        self.assertEqual(self.storage.get_playback_manifest(self.path)['manifest'], self.manifest)
        for query, expected in (({}, len(compressed)), ({'size_basis': 'uncompressed'}, 5)):
            view = self.cached_part(name, verify_sha256='1', **query)
            data = view.do(view.retrieve, view.request, pk=self.session.id).data
            self.assertEqual(data['part_size'], expected)
            self.assertEqual(data['part_sha256'], hashlib.sha256(compressed).hexdigest())
        with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
            self.assertEqual(archive.getmember(name).size, len(compressed))
        # The same uncompressed length cannot hide a change in stored length.
        part.write_bytes(gzip.compress(b'media', compresslevel=0))
        with self.assertRaisesRegex(ValueError, 'size mismatch'):
            self.storage.prepare_offline_tar_file()

    def test_signature_and_legacy_detection_use_files_only(self) -> None:
        self.sign(self.key)
        del self.manifest['signature_version']
        self.meta.write_bytes(json.dumps(self.manifest).encode())
        self.assertEqual(self.status(), 'modified')
        self.sig.unlink()
        with patch.object(self.storage, 'get_storages', return_value=[]):
            self.assertEqual(self.status(), 'unsigned')
            with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
                self.assertNotIn(self.sig.name, archive.getnames())

    def test_archive_preserves_signature_and_invalidates_stale_cache(self) -> None:
        self.sign(self.key)
        for indexed in (False, True):
            if indexed:
                index = self.meta.with_name(f'{self.sid}.index.v1.json')
                index.write_bytes(b'{}')
                self.manifest['index'] = {
                    'name': index.name, 'schema': self.storage.INDEX_SCHEMA, 'schema_version': 1,
                    'media_type': self.storage.INDEX_MEDIA_TYPE, 'size': 2,
                    'sha256': hashlib.sha256(index.read_bytes()).hexdigest(),
                }
                self.meta.write_bytes(json.dumps(self.manifest).encode())
                self.sign(self.key)
            path = self.storage.prepare_offline_tar_file()
            with tarfile.open(path) as archive:
                for file in (self.meta, self.sig):
                    member = archive.extractfile(file.name)
                    assert member is not None
                    self.assertEqual(member.read(), file.read_bytes())
            self.assertEqual(self.storage.prepare_offline_tar_file(), path)
            media = self.meta.with_name(self.manifest['files'][0]['name'])
            modified = media.stat().st_mtime_ns
            media.write_bytes(b'other')
            os.utime(media, ns=(modified, modified))
            with tarfile.open(self.storage.prepare_offline_tar_file()) as archive:
                part = archive.extractfile(media.name)
                assert part is not None
                self.assertEqual(part.read(), b'other')
            self.sig.write_bytes(b'changed')
            self.assertNotEqual(self.storage.prepare_offline_tar_file(), path)
