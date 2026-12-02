# -*- coding: utf-8 -*-
#
import datetime
import ipaddress
import logging
import os
import platform
import re
import socket
import textwrap
import time
import uuid
import hmac
import hashlib
from collections import OrderedDict
from collections.abc import Callable as _Callable
from collections.abc import Hashable as _Hashable
from collections.abc import Iterable as _Iterable
from collections.abc import Iterator as _Iterator
from collections.abc import Mapping as _Mapping
from collections.abc import Sequence as _Sequence
from functools import wraps, cached_property
from itertools import chain
from typing import Any as _Any, Literal as _Literal, cast as _cast, overload as _overload

from bs4 import BeautifulSoup
from markdownify import markdownify
import psutil
from django.conf import settings
from django.http import HttpRequest as _HttpRequest
from django.templatetags.static import static
from rest_framework.request import Request as _Request

from common.permissions import ServiceAccountSignaturePermission

UUID_PATTERN = re.compile(r'\w{8}(-\w{4}){3}-\w{12}')
ipip_db = None
type _RequestType = _HttpRequest | _Request


@_overload
def combine_seq[T](s1: _Iterable[T], s2: _Iterable[T], callback: None = None) -> _Iterable[T]: ...


@_overload
def combine_seq[T, R](s1: _Iterable[T], s2: _Iterable[T], callback: _Callable[[T], R]) -> _Iterable[R]: ...


def combine_seq[T, R](
        s1: _Iterable[T], s2: _Iterable[T], callback: _Callable[[T], R] | None = None,
) -> _Iterable[T | R]:
    for s in (s1, s2):
        if not hasattr(s, '__iter__'):
            return []

    seq = chain(s1, s2)
    return map(callback, seq) if callback else seq


def get_logger(name: str = '') -> logging.Logger:
    if '/' in name:
        name = os.path.basename(name).replace('.py', '')
    return logging.getLogger('jumpserver.%s' % name)


def get_syslogger(name: object = '') -> logging.Logger:
    return logging.getLogger('syslog.%s' % name)


def timesince(
        dt: datetime.datetime, since: datetime.datetime | _Literal[''] | None = '', default: str = "just now",
) -> str:
    """
    Returns string representing "time since" e.g.
    3 days, 5 hours.
    """

    if not since:
        since = datetime.datetime.utcnow()

    if since is None:
        return default

    diff = since - dt

    periods = (
        (diff.days / 365, "year", "years"),
        (diff.days / 30, "month", "months"),
        (diff.days / 7, "week", "weeks"),
        (diff.days, "day", "days"),
        (diff.seconds / 3600, "hour", "hours"),
        (diff.seconds / 60, "minute", "minutes"),
        (diff.seconds, "second", "seconds"),
    )

    for period, singular, plural in periods:
        if period:
            return "%d %s" % (period, singular if period == 1 else plural)
    return default


def setattr_bulk[T](seq: _Iterable[T], key: str, value: object) -> _Iterator[T]:
    def set_attr(obj: T) -> T:
        setattr(obj, key, value)
        return obj

    return map(set_attr, seq)


def set_or_append_attr_bulk(seq: _Iterable[object], key: str, value: str) -> None:
    for obj in seq:
        ori = getattr(obj, key, None)
        if ori:
            value += " " + ori
        setattr(obj, key, value)


def capacity_convert(size: str, expect: str = 'auto', rate: float = 1000) -> tuple[float, str]:
    """
    :param size: '100MB', '1G'
    :param expect: 'K, M, G, T
    :param rate: Default 1000, may be 1024
    :return:
    """
    rate_mapping = (
        ('K', rate),
        ('KB', rate),
        ('M', rate ** 2),
        ('MB', rate ** 2),
        ('G', rate ** 3),
        ('GB', rate ** 3),
        ('T', rate ** 4),
        ('TB', rate ** 4),
    )

    rate_mapping = OrderedDict(rate_mapping)

    std_size = 0  # To KB
    for unit in rate_mapping:
        if size.endswith(unit):
            try:
                std_size = float(size.strip(unit).strip()) * rate_mapping[unit]
            except ValueError:
                pass

    if expect == 'auto':
        for unit, rate_ in rate_mapping.items():
            if rate > std_size / rate_ >= 1 or unit == "T":
                expect = unit
                break

    if expect not in rate_mapping:
        expect = 'K'

    expect_size = std_size / rate_mapping[expect]
    return expect_size, expect


def sum_capacity(cap_list: _Iterable[str]) -> tuple[float, str]:
    total = 0
    for cap in cap_list:
        size, _ = capacity_convert(cap, expect='K')
        total += size
    total = '{} K'.format(total)
    return capacity_convert(total, expect='auto')


def get_short_uuid_str() -> str:
    return str(uuid.uuid4()).split('-')[-1]


def is_uuid(seq: object) -> bool:
    if isinstance(seq, uuid.UUID):
        return True
    elif isinstance(seq, str) and UUID_PATTERN.match(seq):
        return True
    elif isinstance(seq, (list, tuple)):
        return all([is_uuid(x) for x in seq])
    return False


def get_request_ip(request: _RequestType) -> str:
    if settings.TRUSTED_IP_VERIFY_ENABLED:
        login_ip = get_trusted_request_ip(request)
    else:
        login_ip = get_common_request_ip(request)
    return login_ip


def get_trusted_request_ip(request: _RequestType) -> str:
    trusted_ip = request.headers.get(settings.TRUSTED_IP_SOURCE_HEADER, '')
    if not trusted_ip:
        logger.warning(
            f"Trusted IP verification enabled but no source header '{settings.TRUSTED_IP_SOURCE_HEADER}' "
            f"found in request."
        )
        return '0.0.0.0'

    signature_header_name = settings.TRUSTED_IP_SIGN_HEADER
    received_signature = request.headers.get(signature_header_name, '')
    if not received_signature:
        logger.warning(
            f"Trusted IP verification enabled but no signature header '{signature_header_name}' "
            f"found in request."
        )
        return '0.0.0.0'

    sign_key = settings.TRUSTED_IP_SIGN_KEY or os.environ.get('HMAC_SIGN_KEY', '')
    expected_signature = hmac.new(
        sign_key.encode(), trusted_ip.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_signature.lower(), received_signature.lower()):
        logger.warning(
            f"Trusted IP verification failed. Expected signature: {expected_signature}, "
            f"Received signature: {received_signature}."
        )
        return '0.0.0.0'

    return trusted_ip


def get_common_request_ip(request: _RequestType) -> str:
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')
    if x_forwarded_for and x_forwarded_for[0]:
        login_ip = x_forwarded_for[0]
        if login_ip.count(':') == 1:
            # format: ipv4:port (非标准格式的 X-Forwarded-For)
            login_ip = login_ip.split(":")[0]
    else:
        login_ip = request.META.get('REMOTE_ADDR', '')
    return login_ip


def get_request_ip_or_data(request: _RequestType) -> object:
    ip = ''

    data = getattr(request, 'data', None)
    if isinstance(data, dict) and data.get('remote_addr', ''):
        permission = ServiceAccountSignaturePermission()
        if permission.has_permission(request, None):
            ip = data.get('remote_addr', '')
    ip = ip or get_request_ip(request)
    return ip


def get_request_user_agent(request: _RequestType) -> str:
    user_agent = request.META.get('HTTP_USER_AGENT', '')
    return user_agent


def validate_ip(ip: str | bytes | int | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    try:
        ipaddress.ip_address(ip)
        return True
    except ValueError:
        pass
    return False


def with_cache[**P, R](func: _Callable[P, R]) -> _Callable[P, R]:
    cache: dict[str, R] = {}
    key = "_{}.{}".format(func.__module__, func.__name__)

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        cached = cache.get(key)
        if cached:
            return cached
        res = func(*args, **kwargs)
        cache[key] = res
        return res

    return wrapper


logger = get_logger(__name__)


def timeit[**P, R](func: _Callable[P, R]) -> _Callable[P, R]:
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        name = func
        for attr in ('__qualname__', '__name__'):
            if hasattr(func, attr):
                name = getattr(func, attr)
                break

        logger.debug("Start call: {}".format(name))
        now = time.time()
        result = func(*args, **kwargs)
        using = (time.time() - now) * 1000
        msg = "Ends  call: {}, using: {:.1f}ms".format(name, using)
        logger.debug(msg)
        return result

    return wrapper


def group_obj_by_count[T](objs: _Sequence[T], count: int = 50) -> list[_Sequence[T]]:
    objs_grouped = [
        objs[i:i + count] for i in range(0, len(objs), count)
    ]
    return objs_grouped


def dict_get_any[K, V](d: _Mapping[K, V], keys: _Iterable[K]) -> V | None:
    for key in keys:
        value = d.get(key)
        if value:
            return value
    return None


# class lazyproperty:
#     def __init__(self, func):
#         self.func = func

#     def __get__(self, instance, cls):
#         if instance is None:
#             return self
#         else:
#             value = self.func(instance)
#             setattr(instance, self.func.__name__, value)
#             return value

lazyproperty = cached_property


def get_disk_usage(path: str | os.PathLike[str]) -> float:
    return psutil.disk_usage(path=os.fspath(path)).percent


def get_cpu_load() -> float:
    cpu_load_1, cpu_load_5, cpu_load_15 = psutil.getloadavg()
    cpu_count = psutil.cpu_count()
    # Preserve the existing TypeError when the host provides no CPU count.
    single_cpu_load_1 = cpu_load_1 / cpu_count  # pyright: ignore[reportOperatorIssue]
    single_cpu_load_1 = '%.2f' % single_cpu_load_1
    return float(single_cpu_load_1)


def get_docker_mem_usage_if_limit() -> float | None:
    try:
        with open('/sys/fs/cgroup/memory/memory.limit_in_bytes') as f:
            limit_in_bytes = int(f.readline())
            total = psutil.virtual_memory().total
            if limit_in_bytes >= total:
                raise ValueError('Not limit')

        with open('/sys/fs/cgroup/memory/memory.usage_in_bytes') as f:
            usage_in_bytes = int(f.readline())

        with open('/sys/fs/cgroup/memory/memory.stat') as f:
            inactive_file = 0
            for line in f:
                if line.startswith('total_inactive_file'):
                    name, inactive_file = line.split()
                    break

                if line.startswith('inactive_file'):
                    name, inactive_file = line.split()
                    continue

            inactive_file = int(inactive_file)
        return ((usage_in_bytes - inactive_file) / limit_in_bytes) * 100

    except Exception:
        return None


def get_memory_usage() -> float:
    usage = get_docker_mem_usage_if_limit()
    if usage is not None:
        return usage
    return psutil.virtual_memory().percent


class Time:
    def __init__(self) -> None:
        self._timestamps = []
        self._msgs = []

    def begin(self) -> None:
        self._timestamps.append(time.time())

    def time(self, msg: object) -> None:
        self._timestamps.append(time.time())
        self._msgs.append(msg)

    def print(self) -> None:
        last, *timestamps = self._timestamps
        for timestamp, msg in zip(timestamps, self._msgs):
            logger.debug(f'TIME_IT: {msg} {timestamp - last}')
            last = timestamp


def bulk_get[K, V, D](d: _Mapping[K, V], keys: _Iterable[K], default: D | None = None) -> list[V | D | None]:
    values = []
    for key in keys:
        values.append(d.get(key, default))
    return values


@_overload
def unique[T: _Hashable](objects: _Iterable[T], key: None = None) -> list[T]: ...


@_overload
def unique[T](objects: _Iterable[T], key: _Callable[[T], _Hashable]) -> list[T]: ...


def unique[T](objects: _Iterable[T], key: _Callable[[T], _Hashable] | None = None) -> list[T]:
    seen = OrderedDict()

    if key is None:
        key = lambda item: _cast(_Hashable, item)

    for obj in objects:
        v = key(obj)
        if v not in seen:
            seen[v] = obj
    return list(seen.values())


def get_file_by_arch(dir: str | os.PathLike[str], filename: str | os.PathLike[str]) -> str:
    platform_name = platform.system()
    arch = platform.machine()

    file_path = os.path.join(
        settings.BASE_DIR, dir, platform_name, arch, filename
    )
    return file_path


def pretty_string(data: object, max_length: int = 128, ellipsis_str: str = '...') -> str:
    """
    params:
       data: abcdefgh
       max_length: 7
       ellipsis_str: ...
   return:
       ab...gh
    """
    data = str(data)
    if len(data) < max_length:
        return data
    remain_length = max_length - len(ellipsis_str)
    half = remain_length // 2
    if half <= 1:
        return data[:max_length]
    start = data[:half]
    end = data[-half:]
    data = f'{start}{ellipsis_str}{end}'
    return data


def group_by_count[T](it: _Sequence[T], count: int) -> list[_Sequence[T]]:
    return [it[i:i + count] for i in range(0, len(it), count)]


def test_ip_connectivity(host: str, port: int | str, timeout: float | None = 0.5) -> bool:
    """
    timeout: seconds
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    result = sock.connect_ex((host, int(port)))
    sock.close()
    if result == 0:
        connectivity = True
    else:
        connectivity = False
    return connectivity


def static_or_direct(logo_path: str) -> str:
    if logo_path.startswith('img/'):
        return static(logo_path)
    else:
        return logo_path


def make_dirs(name: str | bytes | os.PathLike[str] | os.PathLike[bytes], mode: int = 0o755,
              exist_ok: bool = False) -> None:
    """ 默认权限设置为 0o755 """
    return os.makedirs(name, mode=mode, exist_ok=exist_ok)


@_overload
def distinct[T: _Hashable](seq: _Iterable[T], key: None = None) -> list[T]: ...


@_overload
def distinct[T](seq: _Iterable[T], key: _Callable[[T], _Hashable]) -> list[T]: ...


def distinct[T](seq: _Iterable[T], key: _Callable[[T], _Hashable] | None = None) -> list[T]:
    if key is None:
        # 如果未提供关键字参数，则默认使用元素本身作为比较键
        key = lambda item: _cast(_Hashable, item)
    seen = set()
    result = []
    for item in seq:
        k = key(item)
        if k not in seen:
            seen.add(k)
            result.append(item)
    return result


def is_macos() -> bool:
    return platform.system() == 'Darwin'


def convert_html_to_markdown(html_str: str, **options: _Any) -> str:
    markdown = markdownify(html_str, **options)
    markdown = markdown.replace('\n ', '\n')
    return markdown


def convert_html_to_text(html_str: str | bytes | None, body_width: int = 90) -> str:
    soup = BeautifulSoup(html_str or '', 'html.parser')

    for tag in soup(['script', 'style']):
        tag.decompose()

    text = soup.get_text(separator='\n', strip=True)
    text = text.replace('\xa0', ' ')
    lines = [line.strip() for line in text.splitlines()]

    wrapped_lines = []
    for line in lines:
        if not line:
            if wrapped_lines and wrapped_lines[-1] != '':
                wrapped_lines.append('')
            continue
        wrapped = textwrap.fill(line, width=body_width) if body_width else line
        wrapped_lines.append(wrapped)

    return '\n'.join(wrapped_lines).strip()


def many_get[K, V, D](d: _Mapping[K, V], keys: _Iterable[K], default: D | None = None) -> list[V | D | None]:
    res = [d.get(key, default) for key in keys]
    return res


def text_hmac_sha256(text: str, secret_key: str | None = None) -> str:
    secret = settings.SECRET_KEY if secret_key is None else secret_key
    try:
        msg = text.strip().lower().encode('utf-8')
        key = secret.encode("utf-8")
        digest = hmac.new(key, msg, hashlib.sha256).hexdigest()  # 64位十六进制字符串
    except Exception as e:
        logger.error(f"Failed to hmac hash text: {text}, error: {e}")
        digest = ''
    return digest
