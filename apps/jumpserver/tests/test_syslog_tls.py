import datetime
import ipaddress
import logging
import os
import socket
import ssl
import tempfile
import threading
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from jumpserver.conf import Config, default_cert_path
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


class SyslogConfigTests(TestCase):
    def test_syslog_boolean_environment_values(self):
        with patch.dict(os.environ, {'SYSLOG_ENABLE': 'false', 'SYSLOG_USE_SSL': 'true'}):
            config = Config()
            self.assertIs(config.SYSLOG_ENABLE, False)
            self.assertIs(config.SYSLOG_USE_SSL, True)

    def test_optional_certificate_paths(self):
        with tempfile.TemporaryDirectory() as root, patch('jumpserver.conf.PROJECT_DIR', root):
            cert = Path(root) / 'data' / 'certs' / 'syslog_ca.crt'
            self.assertEqual(default_cert_path(cert.name), '')
            cert.parent.mkdir(parents=True)
            cert.touch()
            self.assertEqual(default_cert_path(cert.name), str(cert))
            self.assertEqual(Config({'SYSLOG_SSL_CA': ''}).SYSLOG_SSL_CA, '')
            self.assertEqual(Config({'SYSLOG_SSL_CA': '/custom/ca.pem'}).SYSLOG_SSL_CA, '/custom/ca.pem')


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
                        if b''.join(chunks).endswith('审计'.encode()):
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
            logger.info('审计')
            self.assertTrue(received_event.wait(5))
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
        self.assertEqual(received, ['19 <14>syslog over tls10 <14>审计'.encode()])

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
        self.assertEqual(received, ['19 <14>syslog over tls10 <14>审计'.encode()])

    def test_reconnect_after_write_failure(self):
        handler = TLSSysLogHandler(address=('localhost', 6514), timeout=2)
        self.addCleanup(handler.close)
        self.assertIsNone(handler.socket)
        self.assertEqual(handler.timeout, 2)
        broken = handler.socket = Mock()
        broken.sendall.side_effect = BrokenPipeError()
        record = logging.makeLogRecord({'msg': 'hello', 'levelname': 'INFO'})
        with patch.object(handler, 'handleError') as report:
            handler.emit(record)
            report.assert_called_once_with(record)
        broken.close.assert_called_once()
        self.assertIsNone(handler.socket)

        with patch.object(handler, 'createSocket') as connect:
            connect.side_effect = lambda: setattr(handler, 'socket', Mock())
            handler.emit(record)
            connect.assert_called_once_with()
            handler.socket.sendall.assert_called_once_with(b'9 <14>hello')

    def test_unavailable_collector_backs_off(self):
        handler = TLSSysLogHandler(address=('localhost', 6514))
        self.addCleanup(handler.close)
        record = logging.makeLogRecord({'msg': 'hello', 'levelname': 'INFO'})
        with (
            patch.object(handler, 'createSocket', side_effect=TimeoutError()) as connect,
            patch.object(handler, 'handleError') as report,
            patch('time.monotonic', return_value=100) as clock,
        ):
            handler.emit(record)
            handler.emit(record)
            connect.assert_called_once_with()
            report.assert_called_once_with(record)
            clock.return_value += 2
            handler.emit(record)
            self.assertEqual(connect.call_count, 2)

    def test_invalid_ca_path_does_not_fall_back_to_system_trust(self):
        with self.assertRaises(FileNotFoundError):
            TLSSysLogHandler(address=('localhost', 6514), ssl_ca=self.temp_dir.name + '/missing.crt')
