import os
import socket
import ssl
import time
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
        ssl_server_hostname=None, timeout=3, **kwargs
    ):
        if not isinstance(address, tuple):
            raise ValueError('Syslog SSL only supports TCP addresses')
        if ssl_key and not ssl_cert:
            raise ValueError('SYSLOG_SSL_KEY requires SYSLOG_SSL_CERT')

        if timeout <= 0:
            raise ValueError('SYSLOG_SSL_TIMEOUT must be positive')

        kwargs.pop('socktype', None)
        self.ssl_context = ssl.create_default_context(cafile=ssl_ca or None)
        if not ssl_verify:
            self.ssl_context.check_hostname = False
            self.ssl_context.verify_mode = ssl.CERT_NONE
        if ssl_cert:
            self.ssl_context.load_cert_chain(certfile=ssl_cert, keyfile=ssl_key or None)

        self.ssl_server_hostname = ssl_server_hostname or address[0]
        # Defer the first connection until emit so a collector outage cannot block startup.
        self.retry_at = None
        super().__init__(
            address=address, facility=facility,
            socktype=socket.SOCK_STREAM, timeout=timeout, **kwargs
        )
        self.retry_at = 0

    def createSocket(self):
        if self.retry_at is None:
            return
        super().createSocket()
        try:
            self.socket = self.ssl_context.wrap_socket(
                self.socket, server_hostname=self.ssl_server_hostname
            )
        except Exception:
            self.socket.close()
            self.socket = None
            raise

    def emit(self, record):
        try:
            priority = self.encodePriority(self.facility, self.mapPriority(record.levelname))
            message = f'<{priority}>{self.ident}{self.format(record)}'.encode('utf-8')
            # RFC 5425 section 4.3 counts octets, excluding the length and space.
            frame = b'%d ' % len(message) + message
            if self.socket is None:
                if time.monotonic() < self.retry_at:
                    return
                self.createSocket()
            self.socket.sendall(frame)
        except OSError:
            if self.socket is not None:
                self.socket.close()
                self.socket = None
            else:
                # Back off on connection failures. Retry a broken stream on the next record.
                self.retry_at = time.monotonic() + 1
            self.handleError(record)
        except Exception:
            self.handleError(record)
