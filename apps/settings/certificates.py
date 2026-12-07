import ssl

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import EncryptedField


def certificate_summary(content, filename=''):
    """Validate a PEM trust bundle and expose metadata, never the PEM itself."""
    if 'PRIVATE KEY-----' in content:
        raise serializers.ValidationError(_('A CA certificate must not contain a private key'))
    try:
        ssl.create_default_context(cadata=content)
        certificates = x509.load_pem_x509_certificates(content.encode('ascii'))
        if not certificates:
            raise ValueError('Empty certificate bundle')
    except (ssl.SSLError, ValueError, UnicodeError):
        raise serializers.ValidationError(_('Invalid PEM CA certificate'))

    items = []
    for certificate in certificates:
        key = certificate.public_key()
        if isinstance(key, rsa.RSAPublicKey):
            algorithm = f'RSA {key.key_size}'
        elif isinstance(key, ec.EllipticCurvePublicKey):
            algorithm = f'EC {key.curve.name}'
        else:
            algorithm = type(key).__name__.removesuffix('PublicKey')
        common_names = certificate.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
        fingerprint = certificate.fingerprint(hashes.SHA256()).hex().upper()
        items.append({
            'name': common_names[0].value if common_names else certificate.subject.rfc4514_string(),
            'subject': certificate.subject.rfc4514_string(),
            'issuer': certificate.issuer.rfc4514_string(),
            'not_before': certificate.not_valid_before_utc.isoformat(),
            'not_after': certificate.not_valid_after_utc.isoformat(),
            'fingerprint_sha256': ':'.join(fingerprint[i:i + 2] for i in range(0, len(fingerprint), 2)),
            'serial_number': format(certificate.serial_number, 'X'),
            'public_key_algorithm': algorithm,
        })
    return {'filename': filename, 'size_bytes': len(content.encode('utf-8')), 'certificates': items}


class CertificatePreviewSerializer(serializers.Serializer):
    content = EncryptedField(max_length=1024 * 1024, write_only=True)
    filename = serializers.CharField(max_length=255, required=False, allow_blank=True)

    def validate_filename(self, value):
        return value.replace('\\', '/').rsplit('/', 1)[-1]

    def validate(self, attrs):
        try:
            self.summary = certificate_summary(attrs['content'], attrs.get('filename', ''))
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({'content': exc.detail})
        return attrs
