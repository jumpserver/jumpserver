"""The X.509 profile shared by built-in and enterprise replay certificates."""

import base64
from datetime import datetime, timedelta, timezone
from typing import TypedDict

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from OpenSSL import crypto

SUBJECT = 'JumpServer Recording Signing'
DOCUMENT_SIGNING = x509.ObjectIdentifier('1.3.6.1.5.5.7.3.36')
# Leave space for the JWS header, payload and RSA signature within the 16 KiB limit.
MAX_CHAIN_CHARS = 10000


class CertificateInfo(TypedDict):
    organization: str
    subject: str
    issuer: str
    serial: str
    not_before: str
    not_after: str
    fingerprint: str
    root_fingerprint: str
    path: list[str]


def organization_name(value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= 64 or not value.isprintable():
        raise ValueError('Invalid recording organization')
    return value


def _subject(organization: str) -> x509.Name:
    return x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization_name(organization)),
        x509.NameAttribute(NameOID.COMMON_NAME, SUBJECT),
    ])


def _usage(ca: bool) -> x509.KeyUsage:
    return x509.KeyUsage(digital_signature=not ca, content_commitment=False, key_encipherment=False,
                         data_encipherment=False, key_agreement=False, key_cert_sign=ca, crl_sign=ca,
                         encipher_only=False, decipher_only=False)


def _purpose() -> x509.ExtendedKeyUsage:
    return x509.ExtendedKeyUsage([DOCUMENT_SIGNING])


def make_csr(organization: str, key: rsa.RSAPrivateKey) -> str:
    request = (
        x509.CertificateSigningRequestBuilder().subject_name(_subject(organization))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_usage(False), critical=True)
        .add_extension(_purpose(), critical=False)
        .sign(key, hashes.SHA256())
    )
    return request.public_bytes(serialization.Encoding.PEM).decode('ascii')


def create_ca(key: rsa.RSAPrivateKey, now: datetime) -> x509.Certificate:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'JumpServer Recording CA')])
    return (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365 * 20))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_usage(True), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )


def issue_certificate(
        ca: x509.Certificate, ca_key: rsa.RSAPrivateKey, spki: bytes, organization: str, now: datetime,
) -> x509.Certificate:
    public_key = serialization.load_der_public_key(spki)
    if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size < 2048:
        raise ValueError('Invalid recording public key')
    return (
        x509.CertificateBuilder().subject_name(_subject(organization)).issuer_name(ca.subject)
        .public_key(public_key).serial_number(x509.random_serial_number())
        .not_valid_before(max(now - timedelta(minutes=5), ca.not_valid_before_utc))
        .not_valid_after(min(now + timedelta(days=365 * 3), ca.not_valid_after_utc))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_usage(False), critical=True)
        .add_extension(_purpose(), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )


def encode_certificate(cert: x509.Certificate) -> str:
    return base64.b64encode(cert.public_bytes(serialization.Encoding.DER)).decode('ascii')


def decode_certificate(value: str) -> x509.Certificate:
    return x509.load_der_x509_certificate(base64.b64decode(value, validate=True))


def certificate_pem(value: str) -> str:
    return decode_certificate(value).public_bytes(serialization.Encoding.PEM).decode('ascii')


def parse_bundle(bundle: str) -> list[str]:
    # Do not silently ignore a pasted private key or unrelated PEM blocks.
    if not bundle or len(bundle) > 16384:
        raise ValueError('Invalid recording certificate bundle size')
    certs = x509.load_pem_x509_certificates(bundle.encode('ascii'))
    pem = b''.join(cert.public_bytes(serialization.Encoding.PEM) for cert in certs)
    if ''.join(bundle.split()) != ''.join(pem.decode('ascii').split()):
        raise ValueError('Expected only PEM certificates')
    return [encode_certificate(c) for c in certs]


def public_bytes(cert: x509.Certificate) -> bytes:
    return cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def _common_name(cert: x509.Certificate) -> str:
    attributes = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(attributes) != 1 or not (name := str(attributes[0].value).strip()) or not name.isprintable():
        raise ValueError('Expected a single certificate common name')
    return name


def certificate_info(chain: list[str]) -> CertificateInfo:
    certs = [decode_certificate(value) for value in chain]
    leaf = certs[0]
    names = leaf.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
    if len(names) != 1:
        raise ValueError('Expected a single recording organization')
    return {
        'organization': organization_name(str(names[0].value)),
        'subject': _common_name(leaf), 'issuer': _common_name(certs[1]),
        'serial': format(leaf.serial_number, 'X'),
        'not_before': leaf.not_valid_before_utc.isoformat(),
        'not_after': leaf.not_valid_after_utc.isoformat(),
        'fingerprint': leaf.fingerprint(hashes.SHA256()).hex(),
        'root_fingerprint': certs[-1].fingerprint(hashes.SHA256()).hex(),
        'path': [_common_name(c) for c in reversed(certs)],
    }


def validate_chain(chain: list[str], spki: bytes, at: datetime) -> None:
    """Validate a leaf-first path at enrollment. Replay files cannot enroll trust."""
    if not 2 <= len(chain) <= 6 or len(set(chain)) != len(chain) or sum(map(len, chain)) > MAX_CHAIN_CHARS:
        raise ValueError('Invalid recording certificate chain size')
    certs = [decode_certificate(value) for value in chain]
    leaf, *intermediates, root = certs
    if public_bytes(leaf) != spki or _common_name(leaf) != SUBJECT:
        raise ValueError('Certificate does not match the Terminal signing request')
    certificate_info(chain)
    if root.subject != root.issuer:
        raise ValueError('Missing recording root')
    root.verify_directly_issued_by(root)
    for cert in certs:
        if not cert.not_valid_before_utc <= at < cert.not_valid_after_utc:
            raise ValueError('Recording certificate out of validity period')
        if not isinstance(cert.signature_hash_algorithm, (hashes.SHA256, hashes.SHA384, hashes.SHA512)):
            raise ValueError('Unsupported certificate signature')
        key = cert.public_key()
        if not (isinstance(key, rsa.RSAPublicKey) and key.key_size >= 2048 or
                isinstance(key, ec.EllipticCurvePublicKey) and isinstance(
                    key.curve, (ec.SECP256R1, ec.SECP384R1, ec.SECP521R1)
                )):
            raise ValueError('Unsupported certificate key')
        try:
            ca = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
        except x509.ExtensionNotFound as exc:
            raise ValueError('Missing certificate usage') from exc
        if cert == leaf:
            if ca or usage.key_cert_sign or not usage.digital_signature:
                raise ValueError('Invalid recording certificate usage')
        elif not ca or not usage.key_cert_sign:
            raise ValueError('Invalid recording authority')
        try:
            purposes = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        except x509.ExtensionNotFound:
            continue
        if DOCUMENT_SIGNING not in purposes:
            raise ValueError('Certificate does not allow document signing')
    store = crypto.X509Store()
    store.add_cert(crypto.X509.from_cryptography(root))
    store.set_time(at.astimezone(timezone.utc))
    try:
        verified = crypto.X509StoreContext(
            store, crypto.X509.from_cryptography(leaf), [crypto.X509.from_cryptography(c) for c in intermediates],
        ).get_verified_chain()
    except crypto.X509StoreContextError as exc:
        raise ValueError('Invalid recording certification path') from exc
    if [item.to_cryptography() for item in verified] != certs:
        raise ValueError('Unexpected recording certification path')
