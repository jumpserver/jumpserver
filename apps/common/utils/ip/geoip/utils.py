# -*- coding: utf-8 -*-
#
import ipaddress
import os

import geoip2.database
from django.conf import settings
from django.utils.translation import gettext as _
from geoip2.errors import GeoIP2Error

from .const import DB_FILENAME

__all__ = ['get_ip_city_by_geoip']
reader = None


def init_ip_reader() -> None:
    global reader
    if reader:
        return

    path = os.path.join(settings.DATA_DIR, 'system', DB_FILENAME)
    if not os.path.exists(path):
        path = os.path.join(os.path.dirname(__file__), DB_FILENAME)
    if not os.path.exists(path):
        raise FileNotFoundError(f"IP Database not found, please run `./requirements/static_files.sh`")

    reader = geoip2.database.Reader(path)


def get_ip_city_by_geoip(ip: str) -> str:
    init_ip_reader()

    try:
        is_private = ipaddress.ip_address(ip.strip()).is_private
        if is_private:
            return _('LAN')
    except ValueError:
        return _("Invalid ip")

    try:
        response = reader.city(ip)
    except GeoIP2Error:
        return _("Unknown")

    city_names = response.city.names or {}
    lang = settings.LANGUAGE_CODE[:2]
    if lang == 'zh':
        lang = 'zh-CN'
    city = city_names.get(lang, _("Unknown"))
    return city
