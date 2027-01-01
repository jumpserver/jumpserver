# -*- coding: utf-8 -*-
import os
from threading import Timer

import paramiko
from django.conf import settings

from common.utils.encode import ssh_key_string_to_obj

from .base import ObjectStorage


class SFTPStorage(ObjectStorage):

    def __init__(self, config):
        self.sftp = None
        self.sftp_host = config.get('SFTP_HOST', None)
        self.sftp_port = int(config.get('SFTP_PORT', 22))
        self.sftp_username = config.get('SFTP_USERNAME', '')
        self.sftp_secret_type = config.get('STP_SECRET_TYPE', 'password')
        self.sftp_password = config.get('SFTP_PASSWORD', '')
        self.sftp_private_key = config.get('STP_PRIVATE_KEY', '')
        self.sftp_passphrase = config.get('STP_PASSPHRASE', '')
        self.sftp_root_path = config.get('SFTP_ROOT_PATH', '/tmp')
        self.ssh = paramiko.SSHClient()
        self.connect()

    def connect(self) -> None:
        self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        timeout = settings.OBJECT_STORAGE_CONNECT_TIMEOUT
        read_timeout = settings.OBJECT_STORAGE_READ_TIMEOUT
        password = None
        pkey = None
        if self.sftp_secret_type == 'password':
            password = self.sftp_password
        elif self.sftp_secret_type == 'ssh_key':
            private_key = self.sftp_private_key or ''
            if '\\n' in private_key and '\n' not in private_key:
                private_key = private_key.replace('\\n', '\n')
            pkey = ssh_key_string_to_obj(private_key, password=self.sftp_passphrase or None)
        else:
            raise ValueError('Unsupported SFTP authentication type')
        try:
            self.ssh.connect(
                self.sftp_host, self.sftp_port, self.sftp_username, password=password, pkey=pkey,
                timeout=timeout, banner_timeout=timeout, auth_timeout=read_timeout, channel_timeout=timeout,
            )
            # Paramiko waits for the subsystem and protocol version before exposing the channel.
            transport = self.ssh.get_transport()
            if transport is None:
                raise paramiko.SSHException("SFTP transport did not connect")
            timer = Timer(read_timeout, transport.close)
            timer.start()
            try:
                self.sftp = self.ssh.open_sftp()
            finally:
                timer.cancel()
            channel = self.sftp.get_channel()
            if channel is None:
                raise paramiko.SSHException("SFTP channel did not open")
            channel.settimeout(read_timeout)
        except Exception:
            self.ssh.close()
            raise

    def confirm_connected(self):
        try:
            self.sftp.getcwd()
        except Exception as e:
            self.connect()

    def upload(self, src, target):
        local_file = src
        remote_file = os.path.join(self.sftp_root_path, target)
        try:
            self.confirm_connected()
            mode = os.stat(local_file).st_mode
            remote_dir = os.path.dirname(remote_file)
            if not self.check_dir_exist(remote_dir):
                self.sftp.mkdir(remote_dir)
            self.sftp.put(local_file, remote_file)
            self.sftp.chmod(remote_file, mode)
            return True, None
        except Exception as e:
            return False, e

    def download(self, src: str, target: str) -> tuple[bool, Exception | None]:
        remote_file = os.path.join(self.sftp_root_path, src)
        local_file = target
        self.confirm_connected()
        try:
            local_dir = os.path.dirname(local_file)
            if not os.path.exists(local_dir):
                os.makedirs(local_dir)
            if self.sftp is None:
                raise OSError('SFTP storage unavailable')
            mode = self.sftp.stat(remote_file).st_mode
            self.sftp.get(remote_file, local_file)
            if mode is not None:
                os.chmod(local_file, mode)
            return True, None
        except Exception as e:
            return False, e

    def delete(self, path):
        path = os.path.join(self.sftp_root_path, path)
        self.confirm_connected()
        if not self.check_dir_exist(path):
            raise FileNotFoundError('File not exist error(%s)' % path)
        try:
            self.sftp.remove(path)
            return True, None
        except Exception as e:
            return False, e

    def check_dir_exist(self, d):
        self.confirm_connected()
        try:
            self.sftp.stat(d)
            return True
        except Exception:
            return False

    def mkdir(self, dirs):
        self.confirm_connected()
        try:
            if not self.check_dir_exist(dirs):
                self.sftp.mkdir(dirs)
            return True, None
        except Exception as e:
            return False, e

    def exists_strict(self, path: str) -> bool:
        self.confirm_connected()
        if self.sftp is None:
            raise OSError('SFTP storage unavailable')
        try:
            self.sftp.stat(os.path.join(self.sftp_root_path, path))
            return True
        except FileNotFoundError:
            return False

    def exists(self, target: str) -> bool:
        try:
            return self.exists_strict(target)
        except Exception:
            return False

    def close(self):
        self.sftp.close()
        self.ssh.close()
