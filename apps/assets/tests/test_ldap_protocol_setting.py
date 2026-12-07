from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.test import override_settings
from rest_framework.test import APITestCase

from assets.models import Platform
from users.models import User


def make_ca():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'ldap-ca-test')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - timedelta(hours=1)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    pem_key = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    return cert.public_bytes(serialization.Encoding.PEM).decode(), pem_key


# Windows AD platforms are only listed with a valid license.
@override_settings(XPACK_LICENSE_IS_VALID=True)
class LdapProtocolSettingTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(User.objects.create(username='ldap-ca-admin', is_superuser=True))
        self.platform = Platform.objects.create(name='LDAP CA test', category='ds', type='windows_ad')
        self.rdp = self.platform.protocols.create(name='rdp', port=3389, primary=True)
        self.url = f'/api/v1/assets/platforms/{self.platform.pk}/'
        self.ca, self.key = make_ca()

    def save_ca(self, ca_cert):
        return self.client.patch(self.url, {'protocols': [
            {'id': self.rdp.pk, 'name': 'rdp', 'port': 3389, 'primary': True},
            {'name': 'ldap', 'port': 636, 'setting': {'security': 'ldaps', 'ca_cert': ca_cert}},
        ]}, format='json')

    def stored_ca(self):
        protocol = self.platform.protocols.filter(name='ldap').first()
        return protocol and protocol.setting.get('ca_cert')

    def test_invalid_ca_certificates_are_rejected(self):
        for value in ('not-a-certificate', '-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----',
                      self.ca + self.key,
                      # Non-ASCII input must be a 400, not a TypeError from ssl.
                      '﻿' + self.ca, '# 内部根证书\n' + self.ca,
                      self.ca * (1048576 // len(self.ca) + 1)):
            with self.subTest(value=value[:30]):
                response = self.save_ca(value)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn('ca_cert', str(response.data))
                self.assertIsNone(self.stored_ca())

    def test_valid_or_empty_ca_certificate_is_saved(self):
        response = self.save_ca(self.ca)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.stored_ca(), self.ca)

        response = self.save_ca('')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.stored_ca(), '')
