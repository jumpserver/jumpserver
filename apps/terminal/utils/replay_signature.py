"""Verify the component's compact JWS against trusted Terminal public keys."""

import base64
import hashlib
import json
import re
from datetime import datetime
from typing import NotRequired, TypedDict

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings

from common.utils import get_logger
from common.utils.encode import _parse_ssh_private_key
from .replay_certificate import CertificateInfo

logger = get_logger(__name__)
# Do not retain the private key (or cache keys supplied by a recording).
_cached_key: tuple[bytes, bytes | None] | None = None


def terminal_public_key(host_key: str | bytes | None) -> bytes | None:
    global _cached_key
    if not isinstance(host_key, (str, bytes)):
        return None
    raw = host_key.encode() if isinstance(host_key, str) else host_key
    digest = hashlib.sha256(raw).digest()
    cached = _cached_key
    if cached and cached[0] == digest:
        return cached[1]
    try:
        key = _parse_ssh_private_key(raw)
    except (UnsupportedAlgorithm, ValueError, TypeError):
        key = None
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        logger.error('Replay signing requires an RSA Terminal host key of at least 2048 bits')
        _cached_key = (digest, None)
        return None
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    _cached_key = (digest, spki)
    return spki


def replay_issuer_name() -> str:
    """The issuer label belongs to this Core, never to an imported recording."""
    organization = settings.GLOBAL_ORG_DISPLAY_NAME
    if isinstance(organization, str) and organization.strip():
        return organization.strip()
    if settings.XPACK_LICENSE_IS_VALID:
        license_info = settings.XPACK_LICENSE_INFO
        corporation = license_info.get('corporation') if isinstance(license_info, dict) else None
        if isinstance(corporation, str) and corporation.strip():
            return corporation.strip()
    return 'JumpServer'


def replay_signing_key() -> dict[str, str] | None:
    """Allow an authenticated player to recognize this site's key without trusting a package."""
    spki = terminal_public_key(settings.TERMINAL_HOST_KEY)
    if not spki:
        return None
    return {'key_id': hashlib.sha256(spki).hexdigest(), 'issuer': replay_issuer_name()}


class ReplaySignature(TypedDict):
    status: str
    certificate: NotRequired[CertificateInfo]
    issuer: NotRequired[str]
    session_id: NotRequired[str]
    algorithm: NotRequired[str]
    key_id: NotRequired[str]
    signed_at: NotRequired[str]
    meta_sha256: NotRequired[str]


def _decode_segment(segment: bytes) -> bytes:
    decoded = base64.urlsafe_b64decode(segment + b'=' * (-len(segment) % 4))
    if not decoded or base64.urlsafe_b64encode(decoded).rstrip(b'=') != segment:
        raise ValueError('Invalid JWS segment')
    return decoded


def matches_replay_manifest(session_id: str, manifest: bytes, signature: bytes) -> bool:
    """Pair staged uploads by their signed claims. Playback still verifies the signer."""
    try:
        _, encoded, _ = signature.split(b'.')
        claims = json.loads(_decode_segment(encoded))
        return (
            isinstance(claims, dict) and claims.get('session_id') == session_id
            and claims.get('meta_sha256') == hashlib.sha256(manifest).hexdigest()
        )
    except (ValueError, RecursionError):
        return False


def verify_replay_signature(
        session_id: str, manifest: bytes, signature: bytes, *, date_start: datetime | None = None,
) -> ReplaySignature:
    """Verify the session and manifest with a trusted Terminal key.

    Different components can open and finalize a session. The optional signed
    terminal_id records the source reported by the signer.
    """
    from .replay_pki import PKI_ERRORS, retired_key, verified_certificate

    certificate = None
    try:
        header_raw, payload_raw, signature_raw = signature.split(b'.')
        header = json.loads(_decode_segment(header_raw))
        payload = json.loads(_decode_segment(payload_raw))
        value = _decode_segment(signature_raw)
        if (
            not isinstance(header, dict) or not isinstance(payload, dict)
            or header.get('typ') != 'JMS-REPLAY' or header.get('alg') != 'PS256'
            or set(header) - {'x5c'} != {'typ', 'alg', 'kid'}
            or type(payload['version']) is not int or payload['version'] != 1
            or payload['session_id'] != session_id
            or not re.fullmatch(r'[0-9a-f]{64}', payload['meta_sha256'])
            or datetime.fromisoformat(payload['signed_at']).utcoffset() is None
        ):
            return {'status': 'invalid'}
        if 'x5c' in header:
            chain = header['x5c']
            if (
                    'public_key' in payload or not isinstance(chain, list) or not 2 <= len(chain) <= 6
                    or not all(isinstance(item, str) and item for item in chain)
            ):
                return {'status': 'invalid'}
            trusted = verified_certificate(chain, datetime.fromisoformat(payload['signed_at']), date_start)
            if trusted is None:
                return {'status': 'untrusted'}
            spki, certificate = trusted
        else:
            spki = _decode_segment(payload['public_key'].encode('ascii'))
        key_id = hashlib.sha256(spki).hexdigest()
        if header.get('kid') != key_id:
            return {'status': 'invalid'}
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return {'status': 'invalid'}
    except PKI_ERRORS:
        return {'status': 'error'}

    # A retired key may verify only sessions already open when it was retired.
    try:
        current = terminal_public_key(settings.TERMINAL_HOST_KEY)
        trusted_spki = current
        if current != spki and date_start is not None:
            trusted_spki = retired_key(key_id, date_start)
        if not trusted_spki or trusted_spki != spki:
            return {'status': 'untrusted' if current else 'error'}
        key = serialization.load_der_public_key(trusted_spki)
        if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048:
            return {'status': 'error'}
        pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)
        key.verify(value, header_raw + b'.' + payload_raw, pss, hashes.SHA256())
    except InvalidSignature:
        return {'status': 'invalid'}
    except (*PKI_ERRORS, RecursionError):
        return {'status': 'error'}

    matches = hashlib.sha256(manifest).hexdigest() == payload['meta_sha256']
    result: ReplaySignature = {
        'status': 'verified' if matches else 'modified',
        'issuer': certificate['organization'] if certificate else replay_issuer_name(), 'session_id': session_id,
        'algorithm': header['alg'], 'key_id': key_id, 'signed_at': payload['signed_at'],
        'meta_sha256': payload['meta_sha256'],
    }
    if certificate:
        result['certificate'] = certificate
    return result
