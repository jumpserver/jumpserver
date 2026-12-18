import datetime
import ipaddress
import logging
import os
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from jumpserver.conf import Config, default_cert_path
from jumpserver.rewriting.logging import (
    TCPSysLogHandler, TLSSysLogHandler, build_syslog_handler_config,
)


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

    def test_syslog_timeout_and_handler_selection(self):
        self.assertEqual(Config().SYSLOG_TIMEOUT, 3)
        self.assertEqual(Config({'SYSLOG_SSL_TIMEOUT': 7}).SYSLOG_TIMEOUT, 7)
        self.assertEqual(Config({'SYSLOG_TIMEOUT': 5, 'SYSLOG_SSL_TIMEOUT': 7}).SYSLOG_TIMEOUT, 5)

        udp_cfg = build_syslog_handler_config(Config({
            'SYSLOG_ADDR': '127.0.0.1:514',
            'SYSLOG_SOCKTYPE': socket.SOCK_DGRAM,
        }))
        self.assertEqual(udp_cfg['class'], 'logging.handlers.SysLogHandler')

        tcp_cfg = build_syslog_handler_config(Config({
            'SYSLOG_ADDR': '127.0.0.1:5514',
            'SYSLOG_SOCKTYPE': socket.SOCK_STREAM,
            'SYSLOG_TIMEOUT': 4,
        }))
        self.assertEqual(tcp_cfg['class'], 'jumpserver.rewriting.logging.TCPSysLogHandler')
        self.assertEqual(tcp_cfg['timeout'], 4)

        tls_cfg = build_syslog_handler_config(Config({
            'SYSLOG_ADDR': '127.0.0.1:6514',
            'SYSLOG_SOCKTYPE': socket.SOCK_DGRAM,
            'SYSLOG_USE_SSL': True,
            'SYSLOG_SSL_TIMEOUT': 6,
        }))
        self.assertEqual(tls_cfg['class'], 'jumpserver.rewriting.logging.TLSSysLogHandler')
        self.assertEqual(tls_cfg['socktype'], socket.SOCK_STREAM)
        self.assertEqual(tls_cfg['timeout'], 6)


class TCPSysLogHandlerTests(TestCase):
    def test_plain_tcp_reconnects_after_server_restart(self):
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()

        def accept_one_message(ready: threading.Event, out: list[bytes]) -> threading.Thread:
            server = socket.socket()
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(('127.0.0.1', port))
            server.listen(1)
            ready.set()

            def serve() -> None:
                chunks = []
                try:
                    conn, _ = server.accept()
                    with conn:
                        while chunk := conn.recv(4096):
                            chunks.append(chunk)
                            if b'\x00' in chunk:
                                break
                finally:
                    if chunks:
                        out.append(b''.join(chunks))
                    server.close()

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            return thread

        received: list[bytes] = []
        ready1 = threading.Event()
        thread1 = accept_one_message(ready1, received)
        self.assertTrue(ready1.wait(5))

        handler = TCPSysLogHandler(address=('127.0.0.1', port), facility='local2', timeout=2)
        handler.setFormatter(logging.Formatter('jumpserver: %(message)s'))
        logger = logging.getLogger('jumpserver.tests.syslog_tcp')
        logger.propagate = False
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            logger.info('login_log - first')
            thread1.join(5)
            sock = handler.socket
            self.assertIsNotNone(sock)
            assert sock is not None
            self.assertTrue(bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)))

            # Server closed the first TCP connection; simulate outage while no listener is up.
            with patch.object(handler, 'handleError') as report:
                logger.info('login_log - dropped_during_outage')
                report.assert_called_once()
            self.assertIsNone(handler.socket)
            self.assertEqual(handler.dropped_count, 1)

            # Restart listener on the same port and expire retry backoff.
            ready2 = threading.Event()
            thread2 = accept_one_message(ready2, received)
            self.assertTrue(ready2.wait(5))
            handler.retry_at = 0.0

            with self.assertLogs('jumpserver.syslog', level='WARNING') as logs:
                logger.info('login_log - after_recovery')
            thread2.join(5)

            self.assertEqual(handler.dropped_count, 0)
            self.assertTrue(any('recovered after 1 undelivered record(s)' in m for m in logs.output))
            self.assertEqual(
                received,
                [
                    b'<150>jumpserver: login_log - first\x00',
                    b'<150>jumpserver: login_log - after_recovery\x00',
                ],
            )
        finally:
            logger.removeHandler(handler)
            handler.close()

    def test_immediate_reconnect_delivers_record_when_idle_stream_breaks(self):
        handler = TCPSysLogHandler(address=('127.0.0.1', 5514), timeout=2)
        self.addCleanup(handler.close)
        broken = handler.socket = Mock()
        broken.sendall.side_effect = BrokenPipeError()
        replacement = Mock()
        record = logging.makeLogRecord({'msg': 'audit', 'levelname': 'INFO'})

        with (
            patch.object(handler, 'createSocket', side_effect=lambda: setattr(handler, 'socket', replacement)) as connect,
            patch.object(handler, 'handleError') as report,
        ):
            handler.emit(record)
            report.assert_not_called()
            connect.assert_called_once_with()

        broken.close.assert_called_once()
        replacement.sendall.assert_called_once_with(b'<14>audit\x00')
        self.assertEqual(handler.dropped_count, 0)

    def test_peer_fin_while_idle_reconnects_without_dropping_first_record(self):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(2)
        port = server.getsockname()[1]
        self.addCleanup(server.close)

        received: list[bytes] = []
        first_closed = threading.Event()

        def serve_two_connections() -> None:
            for idx in range(2):
                conn, _ = server.accept()
                chunks = []
                with conn:
                    while chunk := conn.recv(4096):
                        chunks.append(chunk)
                        if b'\x00' in chunk:
                            break
                received.append(b''.join(chunks))
                if idx == 0:
                    first_closed.set()

        thread = threading.Thread(target=serve_two_connections, daemon=True)
        thread.start()

        handler = TCPSysLogHandler(address=('127.0.0.1', port), facility='user', timeout=2)
        handler.setFormatter(logging.Formatter('%(message)s'))
        self.addCleanup(handler.close)

        handler.emit(logging.makeLogRecord({'msg': 'first', 'levelname': 'INFO'}))
        self.assertTrue(first_closed.wait(5))
        # Give the kernel loopback FIN a moment to arrive so the client socket enters CLOSE_WAIT.
        threading.Event().wait(0.05)

        handler.emit(logging.makeLogRecord({'msg': 'second', 'levelname': 'INFO'}))
        thread.join(5)

        self.assertEqual(handler.dropped_count, 0)
        self.assertEqual(received, [b'<14>first\x00', b'<14>second\x00'])

    def test_reuses_healthy_silent_tcp_connection_without_timeout_delay(self):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(2)
        port = server.getsockname()[1]
        self.addCleanup(server.close)

        accept_count = 0
        received = bytearray()
        first_received = threading.Event()
        second_received = threading.Event()
        release_conn = threading.Event()

        def serve() -> None:
            nonlocal accept_count
            conn, _ = server.accept()
            accept_count += 1
            with conn:
                while chunk := conn.recv(4096):
                    received.extend(chunk)
                    if received.count(b'\x00') >= 1:
                        first_received.set()
                    if received.count(b'\x00') >= 2:
                        second_received.set()
                        release_conn.wait(5)
                        break

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()

        handler = TCPSysLogHandler(address=('127.0.0.1', port), facility='user', timeout=0.5)
        handler.setFormatter(logging.Formatter('%(message)s'))
        self.addCleanup(handler.close)

        try:
            handler.handle(logging.makeLogRecord({'msg': 'first', 'levelname': 'INFO'}))
            self.assertTrue(first_received.wait(5))
            first_sock = handler.socket
            self.assertIsNotNone(first_sock)
            assert first_sock is not None

            started = time.monotonic()
            handler.handle(logging.makeLogRecord({'msg': 'second', 'levelname': 'INFO'}))
            elapsed = time.monotonic() - started

            self.assertTrue(second_received.wait(5))
            self.assertLess(elapsed, 0.2)
            self.assertIs(handler.socket, first_sock)
            self.assertEqual(first_sock.gettimeout(), 0.5)
            self.assertEqual(accept_count, 1)
            self.assertEqual(bytes(received), b'<14>first\x00<14>second\x00')
        finally:
            release_conn.set()
            thread.join(5)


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
        with (
            patch.object(handler, 'createSocket', side_effect=ConnectionRefusedError()),
            patch.object(handler, 'handleError') as report,
            patch('time.monotonic', return_value=100) as clock,
        ):
            handler.emit(record)
            report.assert_called_once_with(record)
            broken.close.assert_called_once()
            self.assertIsNone(handler.socket)

            clock.return_value += 2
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

    def test_reuses_healthy_tls_connection_without_timeout_delay(self):
        cert, key = create_certificate(self.temp_dir.name, 'server')
        for num_tickets in (0, 2):
            with self.subTest(num_tickets=num_tickets):
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(certfile=cert, keyfile=key)
                context.num_tickets = num_tickets

                server = socket.socket()
                server.bind(('127.0.0.1', 0))
                server.listen(2)
                port = server.getsockname()[1]
                self.addCleanup(server.close)

                accept_count = 0
                received = bytearray()
                first_received = threading.Event()
                second_received = threading.Event()
                release_conn = threading.Event()

                def serve() -> None:
                    nonlocal accept_count
                    connection, _ = server.accept()
                    accept_count += 1
                    with context.wrap_socket(connection, server_side=True) as tls:
                        while chunk := tls.recv(4096):
                            received.extend(chunk)
                            if b'first' in received:
                                first_received.set()
                            if b'second' in received:
                                second_received.set()
                                release_conn.wait(5)
                                break

                thread = threading.Thread(target=serve, daemon=True)
                thread.start()

                handler = TLSSysLogHandler(
                    address=('127.0.0.1', port), facility='user',
                    ssl_ca=cert, timeout=0.5,
                )
                handler.setFormatter(logging.Formatter('%(message)s'))
                self.addCleanup(handler.close)

                try:
                    handler.handle(logging.makeLogRecord({'msg': 'first', 'levelname': 'INFO'}))
                    self.assertTrue(first_received.wait(5))
                    first_sock = handler.socket
                    self.assertIsNotNone(first_sock)
                    assert first_sock is not None

                    started = time.monotonic()
                    handler.handle(logging.makeLogRecord({'msg': 'second', 'levelname': 'INFO'}))
                    elapsed = time.monotonic() - started

                    self.assertTrue(second_received.wait(5))
                    self.assertLess(elapsed, 0.2)
                    self.assertIs(handler.socket, first_sock)
                    self.assertEqual(first_sock.gettimeout(), 0.5)
                    self.assertEqual(accept_count, 1)
                    self.assertEqual(bytes(received), b'9 <14>first10 <14>second')
                finally:
                    release_conn.set()
                    thread.join(5)
