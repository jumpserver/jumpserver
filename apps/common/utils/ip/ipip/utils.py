# -*- coding: utf-8 -*-
#
import os
from typing import TypedDict, cast

from django.conf import settings
import ipdb

__all__ = ['get_ip_city_by_ipip']
ipip_db: ipdb.City | None = None


class IpipCity(TypedDict):
    city: str
    country: str


def init_ipip_db() -> None:
    global ipip_db
    if ipip_db is not None:
        return

    ipip_db_path = os.path.join(settings.DATA_DIR, 'system', 'ipipfree.ipdb')
    if not os.path.exists(ipip_db_path):
        ipip_db_path = os.path.join(os.path.dirname(__file__), 'ipipfree.ipdb')
    if not os.path.exists(ipip_db_path):
        raise FileNotFoundError(f"IP database not found, please run `bash ./requirements/static_files.sh`")
    ipip_db = ipdb.City(ipip_db_path)


def get_ip_city_by_ipip(ip: str) -> IpipCity | None:
    init_ipip_db()

    try:
        info = cast(ipdb.City, ipip_db).find_info(ip, 'CN')
    except ValueError:
        return None
    if not info:
        return None
    return {'city': info.city_name, 'country': info.country_name}
