import os
import socket
import ssl
from datetime import datetime, timedelta
from logging.handlers import SysLogHandler, TimedRotatingFileHandler


class DailyTimedRotatingFileHandler(TimedRotatingFileHandler):
    def rotator(self, source, dest):
        """ Override the original method to rotate the log file daily."""
        dest = self._get_rotate_dest_filename(source)
        if os.path.exists(source) and not os.path.exists(dest):
            # 存在多个服务进程时, 保证只有一个进程成功 rotate
            os.rename(source, dest)

    @staticmethod
    def _get_rotate_dest_filename(source):
        date_yesterday = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
        path = [os.path.dirname(source), date_yesterday, os.path.basename(source)]
        filename = os.path.join(*path)
        os.makedirs(os.path.dirname(filename), exist_ok=True)
        return filename


class TLSSysLogHandler(SysLogHandler):
    def __init__(
        self, address, facility=SysLogHandler.LOG_USER,
        ssl_verify=True, ssl_ca=None, ssl_cert=None, ssl_key=None,
        ssl_server_hostname=None, **kwargs
    ):
        if not isinstance(address, tuple):
            raise ValueError('Syslog SSL only supports TCP addresses')
        if ssl_key and not ssl_cert:
            raise ValueError('SYSLOG_SSL_KEY requires SYSLOG_SSL_CERT')

        kwargs.pop('socktype', None)
        self.ssl_context = ssl.create_default_context(cafile=ssl_ca or None)
        if not ssl_verify:
            self.ssl_context.check_hostname = False
            self.ssl_context.verify_mode = ssl.CERT_NONE
        if ssl_cert:
            self.ssl_context.load_cert_chain(certfile=ssl_cert, keyfile=ssl_key or None)

        self.ssl_server_hostname = ssl_server_hostname or address[0]
        super().__init__(
            address=address, facility=facility,
            socktype=socket.SOCK_STREAM, **kwargs
        )

    def createSocket(self):
        super().createSocket()
        if self.socket is None:
            return
        try:
            self.socket = self.ssl_context.wrap_socket(
                self.socket, server_hostname=self.ssl_server_hostname
            )
        except Exception:
            self.socket.close()
            self.socket = None
            raise
