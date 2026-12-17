from hashlib import sha256
from threading import Lock

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import (
    dh, dsa, ec, ed25519, ed448, rsa, x25519, x448,
)


_FORMATS = {
    b'-----BEGIN PRIVATE KEY-----': 'PKCS#8',
    b'-----BEGIN RSA PRIVATE KEY-----': 'PKCS#1',
    b'-----BEGIN EC PRIVATE KEY-----': 'SEC1',
    b'-----BEGIN DSA PRIVATE KEY-----': 'OpenSSL',
}
_ALGORITHMS = {
    rsa.RSAPrivateKey: 'RSA',
    ec.EllipticCurvePrivateKey: 'EC',
    ed25519.Ed25519PrivateKey: 'Ed25519',
    ed448.Ed448PrivateKey: 'Ed448',
    dsa.DSAPrivateKey: 'DSA',
    dh.DHPrivateKey: 'DH',
    x25519.X25519PrivateKey: 'X25519',
    x448.X448PrivateKey: 'X448',
}

# RSA validation can be expensive. Cache only the digest and public metadata of
# the last LDAP key in this worker, never the PEM or a parsed private key.
_summary_lock = Lock()
_last_summary: tuple[bytes, dict[str, object]] | None = None


def _parse_summary(pem: bytes) -> dict[str, object]:
    header = pem.partition(b'\n')[0].strip()
    if header not in _FORMATS or pem.count(b'-----BEGIN ') != 1:
        return {'invalid': True}
    key = serialization.load_pem_private_key(pem, password=None)
    algorithm = next((name for kind, name in _ALGORITHMS.items() if isinstance(key, kind)), None)
    if not algorithm:
        return {'invalid': True}
    spki = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return {
        'algorithm': algorithm,
        'key_size': getattr(key, 'key_size', None),
        'curve': key.curve.name if isinstance(key, ec.EllipticCurvePrivateKey) else '',
        'format': _FORMATS[header],
        'fingerprint_sha256': sha256(spki).digest().hex(':').upper(),
    }


def ldap_key_summary(content: str | None) -> dict[str, object] | None:
    """Expose only public key metadata, even for malformed or encrypted legacy keys."""
    global _last_summary
    if not content:
        return None
    if not isinstance(content, str) or not content.isascii():
        return {'invalid': True}
    pem = content.strip().encode('ascii')
    digest = sha256(pem).digest()
    with _summary_lock:
        if _last_summary is None or digest != _last_summary[0]:
            summary: dict[str, object]
            try:
                summary = _parse_summary(pem)
            except (TypeError, ValueError, UnsupportedAlgorithm):
                summary = {'invalid': True}
            _last_summary = digest, summary
        return _last_summary[1].copy()
