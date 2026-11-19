from asn1crypto import pem, x509


class DeviceSM2Certificate:
    """Parse SM2 certificates without loading the software GmSSL library."""

    SM2_CURVE_OID = '1.2.156.10197.1.301'
    SM2_WITH_SM3_OID = '1.2.156.10197.1.501'
    EC_PUBLIC_KEY_OID = '1.2.840.10045.2.1'

    def __init__(self, cert_pem):
        cert_type, _, der = pem.unarmor(cert_pem.encode('utf-8'))
        if cert_type != 'CERTIFICATE':
            raise ValueError('Expected an X.509 certificate')
        cert = x509.Certificate.load(der, strict=True)
        tbs = cert['tbs_certificate']
        for algorithm in (cert['signature_algorithm'], tbs['signature']):
            if algorithm['algorithm'].dotted != self.SM2_WITH_SM3_OID:
                raise ValueError('Expected an SM2 with SM3 certificate signature')

        public_key_info = tbs['subject_public_key_info']
        algorithm = public_key_info['algorithm']
        if (algorithm['algorithm'].dotted != self.EC_PUBLIC_KEY_OID
                or algorithm['parameters'].native != self.SM2_CURVE_OID):
            raise ValueError('Expected an SM2 public key')
        public_key = public_key_info['public_key'].native
        if len(public_key) != 65 or public_key[0] != 4:
            raise ValueError('Expected an uncompressed SM2 public key')

        self.public_key = public_key[1:]
        self.subject = cert.subject
        self.issuer = cert.issuer
        self.common_name = self.subject.native.get('common_name')
        self.not_before = tbs['validity']['not_before'].native
        self.not_after = tbs['validity']['not_after'].native
        self.signed_data = tbs.dump()
        self.signature = cert['signature_value'].native
