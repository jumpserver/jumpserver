import socket
import socketserver
from threading import Thread
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from common.storage.jms_storage.ftp import FTPStorage


class FakeFTPHandler(socketserver.StreamRequestHandler):
    # 只实现 FTPStorage 初始化用到的命令
    replies = {
        'USER': '331 password required', 'PASS': '230 logged in',
        'PWD': '257 "/"', 'CWD': '250 ok',
    }

    def handle(self):
        self.wfile.write(b'220 ready\r\n')
        for line in self.rfile:
            command = line.decode().split(' ', 1)[0].strip().upper()
            reply = self.replies.get(command, '502 not implemented')
            self.wfile.write(reply.encode() + b'\r\n')


class FTPStorageTimeoutTests(SimpleTestCase):
    @override_settings(OBJECT_STORAGE_CONNECT_TIMEOUT=0.2)
    def test_unresponsive_server_fails_with_connect_timeout(self):
        # 能建立 TCP 连接但服务器一直不响应: 按连接超时失败, 而不是一直等下去
        result = {}

        def init():
            try:
                FTPStorage({'HOST': '127.0.0.1', 'PORT': port})
            except Exception as e:
                result['error'] = e

        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen(1)
            port = server.getsockname()[1]
            worker = Thread(target=init, daemon=True)
            worker.start()
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertIsInstance(result.get('error'), socket.timeout)

    @override_settings(OBJECT_STORAGE_CONNECT_TIMEOUT=3, OBJECT_STORAGE_READ_TIMEOUT=7)
    def test_connected_client_uses_read_timeout(self):
        server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), FakeFTPHandler)
        server.daemon_threads = True
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with patch('ftplib.socket.create_connection', wraps=socket.create_connection) as create_connection:
            storage = FTPStorage({'HOST': '127.0.0.1', 'PORT': server.server_address[1]})
        self.addCleanup(storage.close)

        self.assertEqual(create_connection.call_args.args[1], 3)
        # 连上后的命令和之后的数据连接都用读超时
        self.assertEqual(storage.client.sock.gettimeout(), 7)
        self.assertEqual(storage.client.timeout, 7)
