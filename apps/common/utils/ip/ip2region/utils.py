import ipaddress
import logging
import mmap
import os
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO, TypedDict, cast

from django.conf import settings
from ip2region import searcher, util
from ip2region.searcher import Searcher

from .const import get_db_filename

logger = logging.getLogger(__name__)


class IpCityInfo(TypedDict):
    city: str
    country: str


class _MappedSearcher(Searcher):
    """Keep the read-only mapping alive for as long as a lookup can use it."""

    def __init__(self, version: util.Version, stream: BinaryIO) -> None:
        content = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ, trackfd=False)
        try:
            # py-ip2region 3.0.6 annotates c_buffer as bytes. It only indexes it
            # for integers and slices it for bytes, both provided by mmap.
            super().__init__(version, None, None, cast(bytes, content))
        except Exception:
            content.close()
            raise
        self._mapping = content

    def close(self) -> None:
        self._mapping.close()


def load_ip2region_database(path: Path, version: int) -> Searcher:
    ip_version = util.IPv4 if version == 4 else util.IPv6
    with path.open('rb') as stream:
        # The client may raise IndexError or a plain Exception for corrupt headers.
        util.verify(stream)
        header = util.load_header(stream)
        if util.version_from_header(header) is not ip_version:
            raise ValueError(f'Expected IPv{version} database: {path}')
        index_start = util.HeaderInfoLength + util.VectorIndexRows * util.VectorIndexCols * util.VectorIndexSize
        if (header.startIndexPtr < index_start or header.endIndexPtr < header.startIndexPtr
                or header.endIndexPtr + ip_version.index_size > os.fstat(stream.fileno()).st_size):
            raise ValueError(f'Truncated IP2Region database: {path}')

        # Bundled files are replaced atomically. A custom database might be
        # truncated in place, which would make a live mapping unsafe to read.
        if path == Path(__file__).with_name(get_db_filename(version)) and not path.is_symlink():
            try:
                return _MappedSearcher(ip_version, stream)
            except (OSError, ValueError, OverflowError, TypeError) as exc:
                logger.warning('Cannot map IP2Region database %s, using a private copy: %s', path, exc)
        stream.seek(0)
        return searcher.new_with_buffer(ip_version, stream.read())


@lru_cache(maxsize=2)
def get_ip2region_searcher(version: int) -> Searcher:
    filename = get_db_filename(version)
    for path in (Path(settings.DATA_DIR) / 'system' / filename, Path(__file__).parent / filename):
        if not path.is_file():
            continue
        try:
            return load_ip2region_database(path, version)
        except Exception as exc:
            logger.warning('Cannot use IP2Region database %s: %s', path, exc)
    raise FileNotFoundError('No valid IP2Region database; run bash requirements/static_files.sh')


def get_ip_city_by_ip2region(ip: str) -> IpCityInfo | None:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return None
    try:
        database = get_ip2region_searcher(address.version)
        region = database.search(str(address))
    except Exception as exc:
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
    if len(city) > 2 and city.endswith('市'):
        city = city[:-1]
    return {'city': city, 'country': country}
