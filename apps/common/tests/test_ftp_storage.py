import os
import socket
import socketserver
import tempfile
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from common.storage.jms_storage.ftp import FTPStorage
from common.storage.ftp_file import FTPFileStorageHandler


class FakeFTPHandler(socketserver.StreamRequestHandler):
    filepath = 'FTP_FILES/test.txt'
    content = b'ftp audit content\n'
    replies = {
        'USER': '331 password required', 'PASS': '230 logged in',
        'PWD': '257 "/"', 'CWD': '250 ok',
    }

    def handle(self):
        self.wfile.write(b'220 ready\r\n')
        transfer_type, passive = 'A', None
        try:
            for line in self.rfile:
                command, _, argument = line.decode().strip().partition(' ')
                command = command.upper()
                if command == 'TYPE':
                    transfer_type = argument
                    reply = '200 type changed'
                elif command == 'SIZE':
                    # Real FTP servers can reject SIZE in their initial ASCII mode.
                    if transfer_type != 'I':
                        reply = '550 SIZE not allowed in ASCII mode'
                    elif argument == self.filepath:
                        reply = '213 {}'.format(len(self.content))
                    else:
                        reply = '550 file not found'
                elif command == 'PASV':
                    if passive:
                        passive.close()
                    passive = socket.socket()
                    passive.bind(('127.0.0.1', 0))
                    passive.listen(1)
                    passive.settimeout(5)
                    port = passive.getsockname()[1]
                    reply = '227 Entering Passive Mode (127,0,0,1,{},{})'.format(port // 256, port % 256)
                elif command == 'RETR' and argument == self.filepath and passive:
                    self.wfile.write(b'150 opening data connection\r\n')
                    connection, _ = passive.accept()
                    with connection:
                        connection.sendall(self.content)
                    passive.close()
                    passive = None
                    reply = '226 transfer complete'
                else:
                    reply = self.replies.get(command, '502 not implemented')
                self.wfile.write(reply.encode() + b'\r\n')
        finally:
            if passive:
                passive.close()


class FTPStorageTimeoutTests(SimpleTestCase):
    def start_server(self):
        server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), FakeFTPHandler)
        server.daemon_threads = True
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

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
        server = self.start_server()

        with patch('ftplib.socket.create_connection', wraps=socket.create_connection) as create_connection:
            storage = FTPStorage({'HOST': '127.0.0.1', 'PORT': server.server_address[1]})
        self.addCleanup(storage.close)

        self.assertEqual(create_connection.call_args.args[1], 3)
        # 连上后的命令和之后的数据连接都用读超时
        self.assertEqual(storage.client.sock.gettimeout(), 7)
        self.assertEqual(storage.client.timeout, 7)

    def test_fresh_connection_can_find_and_download_audit_file(self):
        server = self.start_server()
        storage = FTPStorage({
            'HOST': '127.0.0.1', 'PORT': server.server_address[1], 'PASV': True,
        })
        self.addCleanup(storage.close)
        handler = FTPFileStorageHandler(SimpleNamespace(filepath=FakeFTPHandler.filepath))

        self.assertEqual(handler.get_file_path(storage=storage),
                         (FakeFTPHandler.filepath, FakeFTPHandler.filepath))
        self.assertFalse(storage.exists('missing.txt'))
        # A reconnect (or another caller) may reset the transfer mode to ASCII.
        storage.client.voidcmd('TYPE A')
        self.assertTrue(storage.exists(FakeFTPHandler.filepath))
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, 'audit.txt')
            ok, error = storage.download(FakeFTPHandler.filepath, target)
            self.assertTrue(ok, error)
            with open(target, 'rb') as downloaded:
                self.assertEqual(downloaded.read(), FakeFTPHandler.content)
