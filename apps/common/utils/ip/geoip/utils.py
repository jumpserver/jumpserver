# -*- coding: utf-8 -*-
#
import ipaddress
import logging
import os

import geoip2.database
from django.conf import settings
from django.utils.translation import gettext as _
from geoip2.errors import GeoIP2Error

from .const import DB_FILENAME

__all__ = ['get_ip_city_by_geoip']
reader = None
logger = logging.getLogger(__name__)


def init_ip_reader() -> None:
    global reader
    if reader:
        return

    for path in (
        os.path.join(settings.DATA_DIR, 'system', DB_FILENAME),
        os.path.join(os.path.dirname(__file__), DB_FILENAME),
    ):
        if not os.path.isfile(path):
            continue
        try:
            reader = geoip2.database.Reader(path)
            return
        except Exception as exc:
            logger.warning('Cannot use GeoIP database %s: %s', path, exc)
    raise FileNotFoundError('No valid GeoIP database; run bash requirements/static_files.sh')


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
