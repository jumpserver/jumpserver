import logging
import os
import socket
import threading
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from jumpserver.conf import Config
from jumpserver.rewriting.logging import TCPSysLogHandler, build_syslog_handler_config


class SyslogTCPTests(TestCase):
    def test_syslog_config_and_handler_selection(self):
        with patch.dict(os.environ, {'SYSLOG_ENABLE': 'false', 'SYSLOG_TIMEOUT': '5'}):
            config = Config()
            self.assertIs(config.SYSLOG_ENABLE, False)
            self.assertEqual(config.SYSLOG_TIMEOUT, 5)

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
        logger = logging.getLogger('jumpserver.tests.syslog_tcp_v4')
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

            with patch.object(handler, 'handleError') as report:
                logger.info('login_log - dropped_during_outage')
                report.assert_called_once()
            self.assertIsNone(handler.socket)
            self.assertEqual(handler.dropped_count, 1)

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

    def test_unavailable_collector_backs_off(self):
        handler = TCPSysLogHandler(address=('localhost', 5514))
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
            self.assertEqual(handler.dropped_count, 2)
            clock.return_value += 2
            handler.emit(record)
            self.assertEqual(connect.call_count, 2)
            self.assertEqual(handler.dropped_count, 3)
