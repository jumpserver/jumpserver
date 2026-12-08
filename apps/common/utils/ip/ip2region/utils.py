import ipaddress
import logging
from functools import lru_cache
from pathlib import Path
from typing import TypedDict

from django.conf import settings
from ip2region import searcher, util
from ip2region.searcher import Searcher

from .const import get_db_filename

logger = logging.getLogger(__name__)


class IpCityInfo(TypedDict):
    city: str
    country: str


@lru_cache(maxsize=2)
def get_ip2region_searcher(version: int) -> Searcher:
    filename = get_db_filename(version)
    path = Path(settings.DATA_DIR) / 'system' / filename
    if not path.is_file():
        path = Path(__file__).parent / filename
    util.verify_from_file(str(path))
    content = util.load_content_from_file(str(path))
    # The full-buffer searcher can be shared across threads without file seeks.
    ip_version = util.IPv4 if version == 4 else util.IPv6
    return searcher.new_with_buffer(ip_version, content)


def get_ip_city_by_ip2region(ip: str) -> IpCityInfo | None:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return None
    try:
        database = get_ip2region_searcher(address.version)
        region = database.search(str(address))
    except (OSError, ValueError) as exc:
        logger.warning('IP2Region lookup failed for IPv%s: %s', address.version, exc)
        return None

    fields = region.split('|')
    if len(fields) != 5:
        return None
    country, province, city, _, country_code = fields
    if country_code != 'CN':
        return None
    # A province is a better fallback than an unknown city placeholder ("0").
    city = city if city and city != '0' else province
    if not city or city == '0':
        return None
    # Keep the city names used in existing login logs (e.g. 上海, 广州).
    return {'city': city.removesuffix('市'), 'country': country}
