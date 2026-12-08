import hashlib
import logging
import os
import tempfile
from pathlib import Path

import geoip2.database
from django.conf import settings

from common.utils.file import download_file
from .geoip.const import DB_FILENAME, DB_SHA256, DB_URL
from .ip2region.const import DB_BASE_URL, DB_SHA256 as IP2REGION_SHA256, get_db_filename
from .ip2region.utils import load_ip2region_database

logger = logging.getLogger(__name__)


def has_system_database(path: Path, version: int | None) -> bool:
    try:
        if not path.is_file():
            return False
        if version is None:
            with geoip2.database.Reader(str(path)):
                pass
        else:
            load_ip2region_database(path, version).close()
        return True
    except Exception as exc:
        logger.warning('Cannot use IP database override %s: %s', path, exc)
        return False


def download_ip_databases(base_dir: str | Path) -> None:
    databases: list[tuple[str, str, str, str, int | None]] = [
        ('geoip', DB_FILENAME, DB_URL, DB_SHA256, None),
    ]
    databases.extend(
        ('ip2region', get_db_filename(version), f'{DB_BASE_URL}/ip2region_v{version}.xdb', checksum, version)
        for version, checksum in IP2REGION_SHA256.items()
    )
    for directory, filename, url, checksum, version in databases:
        # Operator-provided databases may be newer, custom, or mounted read-only.
        # Validate their format, but never write to DATA_DIR/system.
        if has_system_database(Path(settings.DATA_DIR) / 'system' / filename, version):
            continue
        path = Path(base_dir) / directory / filename
        if path.is_file():
            with path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() == checksum:
                    continue
        logger.info('Download IP database: %s', path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=filename + '.', delete=False) as stream:
            temporary_path = Path(stream.name)
        try:
            download_file(url, str(temporary_path))
            with temporary_path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != checksum:
                    raise ValueError(f'IP database checksum mismatch: {url}')
            temporary_path.chmod(0o644)
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)
