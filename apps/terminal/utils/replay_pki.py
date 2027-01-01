"""One encrypted Setting per installation, independent of recording storage."""

import base64
import hashlib
from datetime import datetime, timedelta
from typing import Literal, TypedDict

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.core import signing
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from common.utils import get_logger
from common.utils.encode import _parse_ssh_private_key
from settings.certificates import certificate_summary
from settings.models import Setting
from .replay_certificate import (
    CertificateInfo, certificate_info, certificate_pem, create_ca, decode_certificate, encode_certificate,
    issue_certificate, make_csr, parse_bundle, public_bytes, validate_chain,
)
from .replay_signature import replay_issuer_name, terminal_public_key

logger = get_logger(__name__)
RENEW_BEFORE = timedelta(days=30)
SALT = 'jumpserver.replay.pki'
PKI_ERRORS = (ValueError, DatabaseError, KeyError, TypeError, InvalidSignature, UnsupportedAlgorithm,
              signing.BadSignature, x509.DuplicateExtension, x509.UnsupportedGeneralNameType)


class Credential(TypedDict):
    source: Literal['builtin', 'enterprise']
    chain: list[str]
    retired_at: str | None


class Keyring(TypedDict):
    root: str
    encrypted_key: str
    current: Credential
    history: list[Credential]


class RetiredKey(TypedDict):
    public_key: str
    retired_at: str


class TrustStore(TypedDict):
    authority: Keyring | None
    retired_keys: dict[str, RetiredKey]


class StoredCertificate(CertificateInfo):
    source: Literal['builtin', 'enterprise']
    root: str


class PreviousCertificate(StoredCertificate):
    retired_at: str | None


class CertificateSettings(StoredCertificate):
    status: str
    certificate: str
    summary: dict[str, object]
    history: list[PreviousCertificate]


def _password() -> bytes:
    return salted_hmac(SALT + '.private', 'PKCS8', algorithm='sha256').digest()


def _spki() -> bytes:
    key = terminal_public_key(settings.TERMINAL_HOST_KEY)
    if not key:
        raise ValueError('Missing Terminal RSA key')
    return key


def _issue(ca: x509.Certificate, key: rsa.RSAPrivateKey, spki: bytes, name: str, now: datetime) -> Credential:
    leaf = issue_certificate(ca, key, spki, name, now)
    return {'source': 'builtin', 'chain': [encode_certificate(leaf), encode_certificate(ca)], 'retired_at': None}


def _initialize(now: datetime, name: str) -> Keyring:
    spki = _spki()
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    root = create_ca(ca_key, now)
    encrypted = ca_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(_password()),
    )
    return {'root': encode_certificate(root), 'encrypted_key': encrypted.decode('ascii'),
            'current': _issue(root, ca_key, spki, name, now), 'history': []}


def _builtin(store: Keyring, name: str, now: datetime) -> Credential:
    root = decode_certificate(store['root'])
    key = serialization.load_pem_private_key(store['encrypted_key'].encode('ascii'), password=_password())
    if not isinstance(key, rsa.RSAPrivateKey) or key.public_key() != root.public_key():
        raise ValueError('Invalid internal authority')
    if root.not_valid_after_utc <= now + RENEW_BEFORE:
        # Roll over only an authenticated built-in authority. _replace retains
        # the public root with its original recordings, never the old CA key.
        renewed = _initialize(now, name)
        store['root'] = renewed['root']
        store['encrypted_key'] = renewed['encrypted_key']
        return renewed['current']
    return _issue(root, key, _spki(), name, now)


def _decode(row: Setting) -> TrustStore:
    # A missing decryption key or damaged ciphertext must not create a new CA.
    value = row.cleaned_value if row.encrypted else None
    if not isinstance(value, str) or not value:
        raise signing.BadSignature('Cannot decrypt the recording authority')
    return signing.loads(value, salt=SALT)


def _load() -> TrustStore | None:
    row = Setting.objects.filter(name=Setting.REPLAY_AUTHORITY).first()
    return _decode(row) if row else None


def _lock_store() -> tuple[Setting, TrustStore]:
    # All writes run inside atomic(). The unique setting name serializes first
    # use across Core nodes, and select_for_update protects subsequent changes.
    row, created = Setting.objects.select_for_update().get_or_create(
        name=Setting.REPLAY_AUTHORITY, defaults={'category': 'internal', 'encrypted': True},
    )
    if created:
        return row, {'authority': None, 'retired_keys': {}}
    return row, _decode(row)


def _save(row: Setting, data: TrustStore) -> None:
    row.cleaned_value = signing.dumps(data, salt=SALT, compress=True)
    row.save(update_fields=['value'])


def save_retired_key(spki: bytes) -> None:
    with transaction.atomic():
        row, data = _lock_store()
        data['retired_keys'][hashlib.sha256(spki).hexdigest()] = {
            'public_key': base64.b64encode(spki).decode('ascii'), 'retired_at': timezone.now().isoformat(),
        }
        _save(row, data)


def retired_key(key_id: str, date_start: datetime) -> bytes | None:
    data = _load()
    record = data['retired_keys'].get(key_id) if data else None
    if not record or date_start > datetime.fromisoformat(record['retired_at']):
        return None
    return base64.b64decode(record['public_key'], validate=True)


def _replace(store: Keyring, credential: Credential, now: datetime) -> None:
    previous = store['current']
    previous['retired_at'] = now.isoformat()
    store['history'] = [old for old in store['history'] if old['chain'] != credential['chain']]
    store['history'].append(previous)
    store['current'] = credential


def _status(credential: Credential, now: datetime) -> str:
    certs = [decode_certificate(value) for value in credential['chain']]
    if public_bytes(certs[0]) != _spki():
        return 'key_changed'
    if any(not cert.not_valid_before_utc <= now < cert.not_valid_after_utc for cert in certs):
        return 'expired'
    if any(cert.not_valid_after_utc <= now + RENEW_BEFORE for cert in certs):
        return 'expiring'
    return 'valid'


def _needs_renewal(store: Keyring, now: datetime) -> bool:
    current = store['current']
    return current['source'] == 'builtin' and _status(current, now) != 'valid'


def _certificate_store() -> tuple[Keyring, dict[str, RetiredKey]]:
    # Fast path for frequent component heartbeats. Recheck after taking the writer lock.
    data = _load()
    if data and data['authority'] and not _needs_renewal(data['authority'], timezone.now()):
        return data['authority'], data['retired_keys']
    with transaction.atomic():
        row, data = _lock_store()
        store = data['authority']
        now = timezone.now()
        if store is None:
            name = replay_issuer_name().strip()[:64]
            store = _initialize(now, name if name.isprintable() else 'JumpServer')
            data['authority'] = store
        elif _needs_renewal(store, now):
            org = certificate_info(store['current']['chain'])['organization']
            _replace(store, _builtin(store, org, now), now)
        else:
            return store, data['retired_keys']
        _save(row, data)
        return store, data['retired_keys']


def certificates() -> Keyring:
    return _certificate_store()[0]


def validate_bundle(bundle: str) -> list[str]:
    chain = parse_bundle(bundle)
    validate_chain(chain, _spki(), timezone.now())
    return chain


def update_certificate(*, fingerprint: str, organization: str = '', bundle: str = '') -> None:
    with transaction.atomic():
        row, data = _lock_store()
        store = data['authority']
        if not store or certificate_info(store['current']['chain'])['fingerprint'] != fingerprint:
            raise ValueError('Recording certificate changed. Refresh before updating')
        now = timezone.now()
        if bundle:
            credential: Credential = {'source': 'enterprise', 'chain': validate_bundle(bundle), 'retired_at': None}
        else:
            credential = _builtin(store, organization, now)
        if store['current']['chain'] == credential['chain']:
            return
        _replace(store, credential, now)
        _save(row, data)


def signing_request(organization: str) -> str:
    key = _parse_ssh_private_key(settings.TERMINAL_HOST_KEY)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise ValueError('Missing Terminal RSA key')
    return make_csr(organization, key)


def certificate_settings() -> CertificateSettings:
    store = certificates()
    current = store['current']
    chain = current['chain']
    pem = [certificate_pem(value) for value in chain]
    return {
        **certificate_info(chain), 'source': current['source'], 'status': _status(current, timezone.now()),
        'certificate': pem[0], 'root': pem[-1], 'summary': certificate_summary(''.join(pem), filename=None),
        'history': [
            {**certificate_info(old['chain']), 'source': old['source'], 'retired_at': old['retired_at'],
             'root': certificate_pem(old['chain'][-1])}
            for old in reversed(store['history'])
        ],
    }


def component_chain() -> list[str]:
    try:
        current = certificates()['current']
        if _status(current, timezone.now()) in ('valid', 'expiring'):
            return current['chain']
        logger.error('The enterprise replay certificate is expired or does not match the Terminal key')
    except PKI_ERRORS:
        logger.exception('Replay certificates unavailable')
    # An explicitly empty chain prevents downgrading to the legacy protocol.
    return []


def signing_pins() -> list[dict[str, str | None]]:
    try:
        store, retired_keys = _certificate_store()
        current = _spki()
        pins: list[dict[str, str | None]] = []
        for item in [store['current'], *store['history']]:
            # Online verification applies both retirement dates. A key can
            # be replaced before the next component fetch renews its certificate.
            retired = item['retired_at']
            spki = public_bytes(decode_certificate(item['chain'][0]))
            if spki != current:
                key = retired_keys.get(hashlib.sha256(spki).hexdigest())
                if not key:
                    continue
                if not retired or datetime.fromisoformat(key['retired_at']) < datetime.fromisoformat(retired):
                    retired = key['retired_at']
            info = certificate_info(item['chain'])
            pins.append({'fingerprint': info['fingerprint'], 'root_fingerprint': info['root_fingerprint'],
                         'retired_at': retired})
        return pins
    except PKI_ERRORS:
        logger.exception('Cannot read trusted recording certificates')
        return []


def verified_certificate(
        chain: list[str], signed_at: datetime, date_start: datetime | None,
) -> tuple[bytes, CertificateInfo] | None:
    # Never use a root embedded in an archive as a trust anchor. The exact chain
    # must already have been issued or approved locally for this Terminal key.
    data = _load()
    if not data or not data['authority']:
        return None
    store = data['authority']
    for record in [store['current'], *reversed(store['history'])]:
        if chain != record['chain']:
            continue
        retired = record['retired_at']
        if retired and (date_start is None or date_start > datetime.fromisoformat(retired)):
            return None
        if signed_at > timezone.now() + timedelta(minutes=5):
            raise ValueError('Unexpected recording signing time')
        trusted = record['chain']
        spki = public_bytes(decode_certificate(trusted[0]))
        validate_chain(trusted, spki, signed_at)
        return spki, certificate_info(trusted)
    return None
