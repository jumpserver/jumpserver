import logging
import os
import select
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta
from logging.handlers import SysLogHandler, TimedRotatingFileHandler
from typing import Any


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


class TCPSysLogHandler(SysLogHandler):
    retry_interval: float = 1.0
    alert_interval: float = 60.0

    def __init__(
        self,
        address: tuple[str, int],
        facility: int | str = SysLogHandler.LOG_USER,
        timeout: float = 3,
        **kwargs: Any,
    ) -> None:
        if not isinstance(address, tuple):
            raise ValueError('TCP Syslog only supports (host, port) addresses')
        if timeout <= 0:
            raise ValueError('SYSLOG_TIMEOUT must be positive')

        kwargs.pop('socktype', None)
        self.tcp_address: tuple[str, int] = address
        self.timeout = timeout
        self._pid = os.getpid()
        self._local = threading.local()
        self.dropped_count = 0
        self.last_alert_at: float | None = None
        # Defer the first connection until emit so a collector outage cannot block startup.
        self.retry_at: float | None = None
        super().__init__(
            address=address, facility=facility,
            socktype=socket.SOCK_STREAM, **kwargs
        )
        self.timeout = timeout
        self.retry_at = 0.0

    def _configure_socket(self, sock: socket.socket) -> socket.socket:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            keepidle = getattr(socket, 'TCP_KEEPIDLE', None) or getattr(socket, 'TCP_KEEPALIVE', None)
            keepintvl = getattr(socket, 'TCP_KEEPINTVL', None)
            keepcnt = getattr(socket, 'TCP_KEEPCNT', None)
            if keepidle is not None:
                sock.setsockopt(socket.IPPROTO_TCP, keepidle, 60)
            if keepintvl is not None:
                sock.setsockopt(socket.IPPROTO_TCP, keepintvl, 10)
            if keepcnt is not None:
                sock.setsockopt(socket.IPPROTO_TCP, keepcnt, 3)
        except (AttributeError, OSError):
            pass
        return sock

    def _close_socket(self) -> None:
        if self.socket is not None:
            sock, self.socket = self.socket, None
            try:
                sock.close()
            except OSError:
                pass

    @staticmethod
    def _is_socket_readable(sock: socket.socket) -> bool:
        poll_fn = getattr(select, 'poll', None)
        if poll_fn is not None:
            poller = poll_fn()
            event_mask = (
                getattr(select, 'POLLIN', 1)
                | getattr(select, 'POLLPRI', 2)
                | getattr(select, 'POLLERR', 8)
                | getattr(select, 'POLLHUP', 16)
            )
            poller.register(sock, event_mask)
            return bool(poller.poll(0))
        readable, _, exceptional = select.select([sock], [], [sock], 0)
        return bool(readable or exceptional)

    def _is_peer_closed(self) -> bool:
        sock = self.socket
        if not isinstance(sock, socket.socket):
            return False
        if sock.fileno() < 0:
            return True
        try:
            if not self._is_socket_readable(sock):
                return False
        except OSError:
            return True

        orig_timeout = sock.gettimeout()
        try:
            sock.settimeout(0.0)
            data = socket.socket.recv(sock, 1, socket.MSG_PEEK)
            return data == b''
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            return True
        finally:
            try:
                sock.settimeout(orig_timeout)
            except OSError:
                pass

    def createSocket(self) -> None:
        if self.retry_at is None:
            return
        self.unixsocket = False
        self.socktype = socket.SOCK_STREAM
        sock = socket.create_connection(self.tcp_address, timeout=self.timeout)
        self._pid = os.getpid()
        try:
            sock.settimeout(self.timeout)
            self.socket = self._configure_socket(sock)
        except Exception:
            sock.close()
            self.socket = None
            raise

    def format_frame(self, record: logging.LogRecord) -> bytes:
        msg = self.format(record)
        if self.ident:
            msg = self.ident + msg
        if self.append_nul:
            msg += '\000'
        priority = self.encodePriority(self.facility, self.mapPriority(record.levelname))
        return f'<{priority}>{msg}'.encode('utf-8')

    def _record_failure(self, now: float, exc: BaseException | None = None) -> None:
        self.dropped_count += 1
        if exc is not None and (
            self.last_alert_at is None or now - self.last_alert_at >= self.alert_interval
        ):
            self.last_alert_at = now
            host, port = self.tcp_address
            reason = f'{type(exc).__name__}: {exc}' if str(exc) else type(exc).__name__
            logging.getLogger('jumpserver.syslog').warning(
                'Syslog TCP delivery to %s:%s failed (%s); %d record(s) undelivered in current outage',
                host, port, reason, self.dropped_count,
            )

    def _record_recovery(self) -> None:
        if self.dropped_count > 0:
            dropped = self.dropped_count
            self.dropped_count = 0
            self.last_alert_at = None
            host, port = self.tcp_address
            logging.getLogger('jumpserver.syslog').warning(
                'Syslog TCP connection to %s:%s recovered after %d undelivered record(s)',
                host, port, dropped,
            )

    def _connect_and_send(self, frame: bytes) -> None:
        try:
            self.createSocket()
            if self.socket is None:
                raise OSError('Syslog socket was not initialized')
            self.socket.sendall(frame)
        except OSError:
            self._close_socket()
            self.retry_at = time.monotonic() + self.retry_interval
            raise

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(self._local, 'in_emit', False):
            return
        self._local.in_emit = True
        try:
            frame = self.format_frame(record)
            if self.socket is not None and (self._pid != os.getpid() or self._is_peer_closed()):
                self._close_socket()

            if self.socket is None:
                now = time.monotonic()
                if self.retry_at is not None and now < self.retry_at:
                    self._record_failure(now)
                    return
                try:
                    self._connect_and_send(frame)
                except OSError as exc:
                    self._record_failure(time.monotonic(), exc)
                    self.handleError(record)
                    return
            else:
                try:
                    self.socket.sendall(frame)
                except OSError:
                    self._close_socket()
                    try:
                        self._connect_and_send(frame)
                    except OSError as exc:
                        self._record_failure(time.monotonic(), exc)
                        self.handleError(record)
                        return

            self._record_recovery()
        except Exception:
            self.handleError(record)
        finally:
            self._local.in_emit = False


class TLSSysLogHandler(TCPSysLogHandler):
    def __init__(
        self,
        address: tuple[str, int],
        facility: int | str = SysLogHandler.LOG_USER,
        ssl_verify: bool = True,
        ssl_ca: str | None = None,
        ssl_cert: str | None = None,
        ssl_key: str | None = None,
        ssl_server_hostname: str | None = None,
        timeout: float = 3,
        **kwargs: Any,
    ) -> None:
        if not isinstance(address, tuple):
            raise ValueError('Syslog SSL only supports TCP addresses')
        if ssl_key and not ssl_cert:
            raise ValueError('SYSLOG_SSL_KEY requires SYSLOG_SSL_CERT')
        if timeout <= 0:
            raise ValueError('SYSLOG_SSL_TIMEOUT must be positive')

        self.ssl_context = ssl.create_default_context(cafile=ssl_ca or None)
        if not ssl_verify:
            self.ssl_context.check_hostname = False
            self.ssl_context.verify_mode = ssl.CERT_NONE
        if ssl_cert:
            self.ssl_context.load_cert_chain(certfile=ssl_cert, keyfile=ssl_key or None)

        self.ssl_server_hostname = ssl_server_hostname or address[0]
        super().__init__(
            address=address, facility=facility, timeout=timeout, **kwargs
        )

    def _configure_socket(self, sock: socket.socket) -> ssl.SSLSocket:
        configured = super()._configure_socket(sock)
        return self.ssl_context.wrap_socket(
            configured, server_hostname=self.ssl_server_hostname
        )

    def format_frame(self, record: logging.LogRecord) -> bytes:
        priority = self.encodePriority(self.facility, self.mapPriority(record.levelname))
        message = f'<{priority}>{self.ident}{self.format(record)}'.encode('utf-8')
        # RFC 5425 section 4.3 counts octets, excluding the length and space.
        return b'%d ' % len(message) + message


def build_syslog_handler_config(config: Any) -> dict[str, Any]:
    if config.SYSLOG_ADDR == '' or len(config.SYSLOG_ADDR.split(':')) != 2:
        return {}
    host, port = config.SYSLOG_ADDR.split(':')
    handler_config: dict[str, Any] = {
        'class': 'logging.handlers.SysLogHandler',
        'facility': config.SYSLOG_FACILITY,
        'address': (host, int(port)),
        'socktype': config.SYSLOG_SOCKTYPE,
    }
    if getattr(config, 'SYSLOG_USE_SSL', False):
        handler_config.update({
            'class': 'jumpserver.rewriting.logging.TLSSysLogHandler',
            'socktype': socket.SOCK_STREAM,
            'timeout': config.SYSLOG_TIMEOUT,
            'ssl_verify': config.SYSLOG_SSL_VERIFY,
            'ssl_ca': config.SYSLOG_SSL_CA,
            'ssl_cert': config.SYSLOG_SSL_CERT,
            'ssl_key': config.SYSLOG_SSL_KEY,
            'ssl_server_hostname': config.SYSLOG_SSL_SERVER_HOSTNAME,
        })
    elif config.SYSLOG_SOCKTYPE == socket.SOCK_STREAM:
        handler_config.update({
            'class': 'jumpserver.rewriting.logging.TCPSysLogHandler',
            'timeout': config.SYSLOG_TIMEOUT,
        })
    return handler_config
