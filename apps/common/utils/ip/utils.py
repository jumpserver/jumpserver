import ipaddress
import socket
from ipaddress import ip_network, ip_address
from typing import TYPE_CHECKING as _TYPE_CHECKING

from django.conf import settings
from django.utils.translation import gettext as _

if _TYPE_CHECKING:
    from .ip2region.utils import IpCityInfo


def _parse_ip_address(address):
    if not isinstance(address, str):
        return None
    try:
        ip_obj = ip_address(address)
    except ValueError:
        return None
    if getattr(ip_obj, 'scope_id', None) is not None:
        return None
    return ip_obj


def is_ip_address(address):
    """ 192.168.10.1 """
    return _parse_ip_address(address) is not None


def is_ip_network(ip):
    """ 192.168.1.0/24 """
    if not isinstance(ip, str) or '%' in ip:
        return False
    try:
        ip_network(ip)
    except ValueError:
        return False
    else:
        return True


def is_ip_segment(ip):
    """ 10.1.1.1-10.1.1.20 """
    if not isinstance(ip, str):
        return False
    endpoints = ip.split('-')
    if len(endpoints) != 2:
        return False
    start = _parse_ip_address(endpoints[0])
    end = _parse_ip_address(endpoints[1])
    if start is None or end is None:
        return False
    return start.version == end.version


def in_ip_segment(ip, ip_segment):
    if not isinstance(ip_segment, str):
        return False
    endpoints = ip_segment.split('-')
    if len(endpoints) != 2:
        return False
    ip_obj = _parse_ip_address(ip)
    ip1 = _parse_ip_address(endpoints[0])
    ip2 = _parse_ip_address(endpoints[1])
    if ip_obj is None or ip1 is None or ip2 is None:
        return False
    if ip1.version != ip2.version or ip_obj.version != ip1.version:
        return False
    start, end, value = int(ip1), int(ip2), int(ip_obj)
    return min(start, end) <= value <= max(start, end)


def contains_ip(ip, ip_group):
    """
    ip_group:
    [192.168.10.1, 192.168.1.0/24, 10.1.1.1-10.1.1.20, 2001:db8:2de::e13, 2001:db8:1a:1110::/64.]

    """

    if '*' in ip_group:
        return True

    ip_obj = _parse_ip_address(ip)

    for _ip in ip_group:
        if is_ip_address(_ip):
            # 192.168.10.1
            if ip_obj is not None and ip_obj == _parse_ip_address(_ip):
                return True
        elif is_ip_network(_ip):
            # 192.168.1.0/24
            if ip_obj is not None and ip_obj in ip_network(_ip):
                return True
        elif is_ip_segment(_ip):
            # 10.1.1.1-10.1.1.20
            if ip_obj is not None and in_ip_segment(ip, _ip):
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


def get_ip_city_by_geoip(ip: str) -> str:
    from .geoip import get_ip_city_by_geoip as lookup

    return lookup(ip)


def get_ip_city_by_ip2region(ip: str) -> 'IpCityInfo | None':
    from .ip2region import get_ip_city_by_ip2region as lookup

    return lookup(ip)


def get_ip_city(ip: str) -> str:
    if not ip or not isinstance(ip, str):
        return _("Invalid address")
    try:
        address = ip_address(ip.strip())
    except ValueError:
        return _("Invalid ip")
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if address.is_private:
        return _('LAN')
    ip = str(address)

    if settings.LANGUAGE_CODE.startswith('zh'):
        info = get_ip_city_by_ip2region(ip)
        if info:
            return info['city']
    return get_ip_city_by_geoip(ip)


def lookup_domain(domain):
    try:
        addrinfos = socket.getaddrinfo(
            domain, None, socket.AF_UNSPEC, socket.SOCK_DGRAM
        )
        family, _, _, _, sockaddr = addrinfos[0]
        if family == socket.AF_INET:
            return sockaddr[0], ''
        if family == socket.AF_INET6:
            return sockaddr[0], ''
        return domain, ''
    except Exception as e:
        return None, f'Cannot resolve {domain}: Unknown host, {e}'
