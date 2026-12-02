import ipaddress
import socket
from collections.abc import Iterable as _Iterable
from ipaddress import ip_network, ip_address
from typing import cast as _cast

from django.conf import settings
from django.utils.functional import Promise as _Promise
from django.utils.translation import gettext_lazy as _

from .geoip import get_ip_city_by_geoip
from .ipip import get_ip_city_by_ipip


type _IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type _AddressInput = str | bytes | int | _IPAddress
type _NetworkInput = (
    _AddressInput | tuple[_AddressInput] | tuple[_AddressInput, int]
    | ipaddress.IPv4Network | ipaddress.IPv6Network
)


def is_ip_address(address: _AddressInput) -> bool:
    """ 192.168.10.1 """
    try:
        ip_address(address)
    except ValueError:
        return False
    else:
        return True


def is_ip_network(ip: _NetworkInput) -> bool:
    """ 192.168.1.0/24 """
    try:
        ip_network(ip)
    except ValueError:
        return False
    else:
        return True


def is_ip_segment(ip: str) -> bool:
    """ 10.1.1.1-10.1.1.20 """
    endpoints = ip.split('-')
    return len(endpoints) == 2 and all(is_ip_address(endpoint) for endpoint in endpoints)


def in_ip_segment(ip: _AddressInput, ip_segment: str) -> bool:
    ip1, ip2 = ip_segment.split('-')
    endpoints = int(ip_address(ip1)), int(ip_address(ip2))
    address = int(ip_address(ip))
    return min(endpoints) <= address <= max(endpoints)


def contains_ip(ip: _AddressInput, ip_group: _Iterable[str]) -> bool:
    """
    ip_group:
    [192.168.10.1, 192.168.1.0/24, 10.1.1.1-10.1.1.20, 2001:db8:2de::e13, 2001:db8:1a:1110::/64.]

    """

    if '*' in ip_group:
        return True

    for _ip in ip_group:
        if is_ip_address(_ip):
            # 192.168.10.1
            if ip == _ip:
                return True
        elif is_ip_network(_ip) and is_ip_address(ip):
            # 192.168.1.0/24
            if ip_address(ip) in ip_network(_ip):
                return True
        elif is_ip_segment(_ip) and is_ip_address(ip):
            # 10.1.1.1-10.1.1.20
            if in_ip_segment(ip, _ip):
                return True
        else:
            # address / host
            if ip == _ip:
                return True

    return False


def is_ip(self, ip, rule_value):
    if rule_value == '*':
        return True
    elif '/' in rule_value:
        network = ipaddress.ip_network(rule_value)
        return ip in network.hosts()
    elif '-' in rule_value:
        start_ip, end_ip = rule_value.split('-')
        start_ip = ipaddress.ip_address(start_ip)
        end_ip = ipaddress.ip_address(end_ip)
        return start_ip <= ip <= end_ip
    elif len(rule_value.split('.')) == 4:
        return ip == rule_value
    else:
        return ip.startswith(rule_value)


def get_ip_city(ip: object) -> str | _Promise:
    if not ip or not isinstance(ip, str):
        return _("Invalid address")
    if ':' in ip:
        return 'IPv6'

    info = get_ip_city_by_ipip(ip)
    if info:
        city = info.get('city') or _("Unknown")
        country = info.get('country')

        # 国内城市 并且 语言是中文就使用国内
        is_zh = settings.LANGUAGE_CODE.startswith('zh')
        if country == '中国' and is_zh:
            return city
    return get_ip_city_by_geoip(ip)


def lookup_domain(domain: str) -> tuple[str | None, str]:
    try:
        addrinfos = socket.getaddrinfo(
            domain, None, socket.AF_UNSPEC, socket.SOCK_DGRAM
        )
        family, _, _, _, sockaddr = addrinfos[0]
        if family in (socket.AF_INET, socket.AF_INET6):
            return _cast(str, sockaddr[0]), ''
        return domain, ''
    except Exception as e:
        return None, f'Cannot resolve {domain}: Unknown host, {e}'
