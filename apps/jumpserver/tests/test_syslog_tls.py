import datetime
import ipaddress
import logging
import socket
import ssl
import tempfile
import threading
from pathlib import Path
from unittest import TestCase

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from jumpserver.rewriting.logging import TLSSysLogHandler


def create_certificate(directory, filename, *, client=False):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=1))
    )
    if client:
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
    else:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName('localhost'),
                x509.IPAddress(ipaddress.ip_address('127.0.0.1')),
            ]),
            critical=False,
        )
    cert = builder.sign(key, hashes.SHA256())
    cert_path = Path(directory) / f'{filename}.crt'
    key_path = Path(directory) / f'{filename}.key'
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    return str(cert_path), str(key_path)


class TLSSysLogHandlerTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def start_server(self, ssl_context):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        port = server.getsockname()[1]
        received = []
        errors = []
        received_event = threading.Event()

        def serve():
            chunks = []
            try:
                connection, _ = server.accept()
                with ssl_context.wrap_socket(connection, server_side=True) as tls:
                    while chunk := tls.recv(65535):
                        chunks.append(chunk)
                        received_event.set()
            except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                pass
            except Exception as exc:
                errors.append(exc)
            finally:
                if chunks:
                    received.append(b''.join(chunks))
                server.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        return port, received, errors, thread, received_event

    def send_record(self, port, received_event, **handler_kwargs):
        handler = TLSSysLogHandler(
            address=('127.0.0.1', port), facility='user',
            socktype=socket.SOCK_DGRAM, **handler_kwargs
        )
        handler.setFormatter(logging.Formatter('%(message)s'))
        logger = logging.getLogger('jumpserver.tests.syslog_tls')
        logger.propagate = False
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            logger.info('syslog over tls')
            received_event.wait(5)
        finally:
            logger.removeHandler(handler)
            handler.close()

    def test_sends_record_over_tls_with_custom_ca(self):
        cert, key = create_certificate(self.temp_dir.name, 'server')
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=cert, keyfile=key)
        port, received, errors, thread, received_event = self.start_server(context)

        self.send_record(port, received_event, ssl_ca=cert)
        thread.join(5)

        self.assertFalse(errors)
        self.assertTrue(received)
        self.assertIn(b'syslog over tls', received[0])

    def test_sends_record_with_client_certificate(self):
        server_cert, server_key = create_certificate(self.temp_dir.name, 'server')
        client_cert, client_key = create_certificate(
            self.temp_dir.name, 'client', client=True
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=server_cert, keyfile=server_key)
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cafile=client_cert)
        port, received, errors, thread, received_event = self.start_server(context)

        self.send_record(
            port, received_event, ssl_ca=server_cert,
            ssl_cert=client_cert, ssl_key=client_key
        )
        thread.join(5)

        self.assertFalse(errors)
        self.assertTrue(received)
        self.assertIn(b'syslog over tls', received[0])
