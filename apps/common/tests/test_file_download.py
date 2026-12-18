import http.server
import socket
import socketserver
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase

from common.utils import file as file_utils
from common.utils.file import DEFAULT_DOWNLOAD_TIMEOUT, download_file


def start_blackhole_server(test: SimpleTestCase, *, partial_response: bytes | None = None) -> int:
    stop = Event()
    connections: list[socket.socket] = []
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(('127.0.0.1', 0))
    server.listen(4)
    server.settimeout(0.2)
    port = server.getsockname()[1]

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            connections.append(conn)
            try:
                conn.settimeout(0.5)
                try:
                    conn.recv(4096)
                except socket.timeout:
                    pass
                if partial_response is not None:
                    conn.sendall(partial_response)
                stop.wait(5)
            except OSError:
                pass

    thread = Thread(target=serve, daemon=True)
    thread.start()

    def cleanup() -> None:
        stop.set()
        for conn in connections:
            try:
                conn.close()
            except OSError:
                pass
        try:
            server.close()
        except OSError:
            pass
        thread.join(timeout=2)

    test.addCleanup(cleanup)
    return port


class DownloadFileTests(SimpleTestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(self.enterContext(TemporaryDirectory()))

    def _mock_response(self, chunks: list[bytes], *, status_error: Exception | None = None) -> MagicMock:
        response = MagicMock()
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        if status_error is not None:
            response.raise_for_status.side_effect = status_error
        response.iter_content.return_value = iter(chunks)
        return response

    def test_uses_default_timeout_and_streams_non_empty_chunks(self) -> None:
        destination = self.tmp_dir / 'geoip.mmdb'
        response = self._mock_response([b'chunk-1', b'', b'chunk-2'])
        with patch.object(file_utils.requests, 'get', return_value=response) as mock_get:
            download_file('https://example.test/geoip.mmdb', destination)

        mock_get.assert_called_once_with(
            'https://example.test/geoip.mmdb',
            stream=True,
            timeout=DEFAULT_DOWNLOAD_TIMEOUT,
        )
        response.raise_for_status.assert_called_once_with()
        response.iter_content.assert_called_once_with(chunk_size=8192)
        self.assertEqual(destination.read_bytes(), b'chunk-1chunk-2')

    def test_respects_custom_timeout_and_falls_back_when_none(self) -> None:
        cases = [
            (12.5, 12.5),
            ((2, 10), (2, 10)),
            (None, DEFAULT_DOWNLOAD_TIMEOUT),
        ]
        for passed, expected in cases:
            with self.subTest(timeout=passed):
                destination = self.tmp_dir / f'file-{passed}.bin'
                response = self._mock_response([b'ok'])
                with patch.object(file_utils.requests, 'get', return_value=response) as mock_get:
                    download_file('https://example.test/file.bin', str(destination), timeout=passed)
                mock_get.assert_called_once_with(
                    'https://example.test/file.bin',
                    stream=True,
                    timeout=expected,
                )
                self.assertEqual(destination.read_bytes(), b'ok')

    def test_http_error_propagates_without_creating_target(self) -> None:
        destination = self.tmp_dir / 'missing.bin'
        response = self._mock_response([], status_error=requests.HTTPError('404 Not Found'))
        with patch.object(file_utils.requests, 'get', return_value=response):
            with self.assertRaises(requests.HTTPError):
                download_file('https://example.test/missing.bin', str(destination))
        self.assertFalse(destination.exists())

    def test_times_out_when_server_accepts_but_sends_no_response(self) -> None:
        port = start_blackhole_server(self)
        destination = self.tmp_dir / 'hung.bin'
        with self.assertRaises(requests.exceptions.ReadTimeout):
            download_file(f'http://127.0.0.1:{port}/hung.bin', str(destination), timeout=(0.5, 0.2))
        self.assertFalse(destination.exists())

    def test_times_out_when_server_stalls_mid_stream(self) -> None:
        port = start_blackhole_server(
            self,
            partial_response=b'HTTP/1.1 200 OK\r\nContent-Length: 10000\r\n\r\npartial',
        )
        destination = self.tmp_dir / 'partial.bin'
        with self.assertRaises(requests.exceptions.RequestException):
            download_file(f'http://127.0.0.1:{port}/partial.bin', str(destination), timeout=(0.5, 0.2))

    def test_downloads_multi_chunk_payload_from_local_http_server(self) -> None:
        payload = b'jumpserver-ip-db-' * 1200  # > 16 KiB across multiple 8192-byte chunks

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        destination = self.tmp_dir / 'downloaded.bin'
        download_file(f'http://127.0.0.1:{server.server_address[1]}/db.bin', str(destination), timeout=(1, 2))
        self.assertEqual(destination.read_bytes(), payload)
