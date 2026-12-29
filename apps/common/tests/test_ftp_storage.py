import os
import socket
import socketserver
import tempfile
from ftplib import error_perm
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from common.storage import base as storage_base
from common.storage.ftp_file import FTPFileStorageHandler
from common.storage.jms_storage.ftp import FTPStorage


class FakeFTPHandler(socketserver.StreamRequestHandler):
    """
    只实现 FTPStorage 用到的命令, 文件放在 server.files 里。
    和 pyftpdlib 一样, 新连接默认是 ASCII 模式, ASCII 模式下拒绝 SIZE
    """

    def handle(self):
        self.binary = False
        self.data_address = None
        self.reply('220 ready')
        for line in self.rfile:
            command, _, arg = line.decode().strip().partition(' ')
            handler = getattr(self, 'ftp_' + command.upper(), None)
            self.reply(handler(arg) if handler else '502 not implemented')

    def reply(self, text):
        self.wfile.write(text.encode() + b'\r\n')

    def ftp_USER(self, arg):
        return '331 password required'

    def ftp_PASS(self, arg):
        return '230 logged in'

    def ftp_PWD(self, arg):
        return '257 "/"'

    def ftp_CWD(self, arg):
        return '250 ok'

    def ftp_TYPE(self, arg):
        self.binary = arg.upper() == 'I'
        return '200 type set'

    def ftp_SIZE(self, arg):
        if not self.binary:
            return '550 SIZE not allowed in ASCII mode.'
        if arg not in self.server.files:
            return '550 no such file'
        return '213 {}'.format(len(self.server.files[arg]))

    def ftp_PORT(self, arg):
        parts = arg.split(',')
        self.data_address = ('.'.join(parts[:4]), int(parts[4]) * 256 + int(parts[5]))
        return '200 ok'

    def ftp_RETR(self, arg):
        if arg not in self.server.files:
            return '550 no such file'
        self.reply('150 opening data connection')
        with socket.create_connection(self.data_address, timeout=5) as conn:
            conn.sendall(self.server.files[arg])
        return '226 transfer complete'


def start_fake_ftp_server(test, files=None):
    server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), FakeFTPHandler)
    server.daemon_threads = True
    server.files = files or {}
    Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server.server_address[1]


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
        port = start_fake_ftp_server(self)
        with patch('ftplib.socket.create_connection', wraps=socket.create_connection) as create_connection:
            storage = FTPStorage({'HOST': '127.0.0.1', 'PORT': port})
        self.addCleanup(storage.close)

        self.assertEqual(create_connection.call_args.args[1], 3)
        # 连上后的命令和之后的数据连接都用读超时
        self.assertEqual(storage.client.sock.gettimeout(), 7)
        self.assertEqual(storage.client.timeout, 7)


class FTPStorageExistsTests(SimpleTestCase):
    def test_strict_probe_distinguishes_missing_parents_from_denied_listings(self):
        storage = object.__new__(FTPStorage)
        client = Mock()
        storage.client = client
        path = 'day/session/recording.sig'
        denied = error_perm('550 Cannot list')
        for listings, expected in (
            ([[]], False),
            ([['day/session/recording.sig']], True),
            ([denied, ['day/other']], False),
            ([denied, denied, []], False),
            ([denied, ['day/session']], None),
            ([denied, denied, denied], None),
            ([error_perm('530 Not logged in')], None),
        ):
            with self.subTest(listings=listings):
                client.nlst.side_effect = listings
                if expected is None:
                    with self.assertRaises(error_perm):
                        storage.exists_strict(path)
                else:
                    self.assertEqual(storage.exists_strict(path), expected)

    def test_exists_on_new_connection(self):
        # 新连接默认是 ASCII 模式, 部分 FTP 服务此时拒绝 SIZE, 存在的文件不能被判断为不存在
        port = start_fake_ftp_server(self, {'FTP_FILES/a.txt': b'hello'})
        storage = FTPStorage({'HOST': '127.0.0.1', 'PORT': port})
        self.addCleanup(storage.close)
        self.assertTrue(storage.exists('FTP_FILES/a.txt'))
        self.assertFalse(storage.exists('FTP_FILES/missing.txt'))

    def test_ftp_file_downloaded_from_new_connection(self):
        # 审计 FTP 文件下载: 新建 FTP 连接后存在性检查能通过, 并能下载到文件
        path = 'FTP_FILES/2026-11-30/file.txt'
        port = start_fake_ftp_server(self, {path: b'hello ftp'})
        configs = {'SERVER_REPLAY_STORAGE': {'TYPE': 'ftp', 'HOST': '127.0.0.1', 'PORT': port}}
        with tempfile.TemporaryDirectory() as base, \
                patch.object(storage_base, 'get_replay_storage_configs', return_value=configs), \
                patch.object(storage_base, 'close_idle_db_connections'), \
                patch.object(storage_base, 'default_storage',
                             SimpleNamespace(base_location=base, url=lambda name: '/media/' + name)):
            local_path, url = FTPFileStorageHandler(SimpleNamespace(filepath=path)).download()
            self.assertEqual(local_path, path)
            with open(os.path.join(base, path), 'rb') as f:
                self.assertEqual(f.read(), b'hello ftp')
