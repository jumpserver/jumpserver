import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

import requests
from django.test import SimpleTestCase, override_settings

from common.utils import file as file_utils
from common.utils.ip import download
from common.utils.ip.geoip.const import DB_FILENAME, DB_URL
from common.utils.ip.ip2region.const import DB_BASE_URL, get_db_filename
from .ip_database_fixtures import make_xdb
from .test_file_download import start_blackhole_server


class IPDatabaseDownloadTests(SimpleTestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        self.base = self.root / 'bundled'
        self.system = self.root / 'system'
        self.system.mkdir()
        self.enterContext(override_settings(DATA_DIR=directory))
        self.files = {DB_URL: ('geoip', DB_FILENAME, b'bundled MMDB fixture')}
        checksums = {}
        for version in (4, 6):
            content = make_xdb(version)
            self.files[f'{DB_BASE_URL}/ip2region_v{version}.xdb'] = ('ip2region', get_db_filename(version), content)
            checksums[version] = hashlib.sha256(content).hexdigest()
        self.enterContext(patch.object(download, 'DB_SHA256', hashlib.sha256(self.files[DB_URL][2]).hexdigest()))
        self.enterContext(patch.object(download, 'IP2REGION_SHA256', checksums))

    def seed_bundled_files(self) -> None:
        for directory, filename, content in self.files.values():
            path = self.base / directory / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def write_download(self, url: str, destination: str) -> None:
        Path(destination).write_bytes(self.files[url][2])

    def test_custom_readonly_override_is_not_overwritten(self) -> None:
        self.seed_bundled_files()
        override = self.system / get_db_filename(4)
        custom = make_xdb(city='北京市')
        override.write_bytes(custom)
        override.chmod(0o444)
        with patch.object(download, 'download_file') as fetch:
            download.download_ip_databases(self.base)
        fetch.assert_not_called()
        self.assertEqual(override.read_bytes(), custom)
        self.assertEqual(override.stat().st_mode & 0o777, 0o444)
        self.assertEqual(list(self.system.iterdir()), [override])

    def test_invalid_override_keeps_valid_bundle_and_stays_offline(self) -> None:
        self.seed_bundled_files()
        override = self.system / get_db_filename(4)
        override.touch()
        with patch.object(download, 'download_file') as fetch, \
                self.assertLogs(download.logger, level='WARNING'):
            download.download_ip_databases(self.base)
        fetch.assert_not_called()
        self.assertEqual(override.read_bytes(), b'')

    def test_downloads_only_write_bundle_with_readable_permissions(self) -> None:
        override = self.system / get_db_filename(4)
        override.write_bytes(b'corrupt')
        with patch.object(download, 'download_file', side_effect=self.write_download) as fetch, \
                self.assertLogs(download.logger, level='WARNING'):
            download.download_ip_databases(self.base)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(override.read_bytes(), b'corrupt')
        for directory, filename, content in self.files.values():
            path = self.base / directory / filename
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertEqual(list(path.parent.glob(filename + '.*')), [])

    def test_failed_download_preserves_previous_file_and_cleans_temp(self) -> None:
        self.seed_bundled_files()
        target = self.base / 'geoip' / DB_FILENAME
        target.write_bytes(b'previous')

        def corrupt_download(url: str, destination: str) -> None:
            Path(destination).write_bytes(b'bad download')

        with patch.object(download, 'download_file', side_effect=corrupt_download), \
                self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            download.download_ip_databases(self.base)
        self.assertEqual(target.read_bytes(), b'previous')
        self.assertEqual(list(target.parent.glob(DB_FILENAME + '.*')), [])

    def test_concurrent_downloads_use_independent_temporary_files(self) -> None:
        self.seed_bundled_files()
        target = self.base / 'geoip' / DB_FILENAME
        target.unlink()
        barrier = Barrier(2)
        paths: list[str] = []

        def concurrent_download(url: str, destination: str) -> None:
            paths.append(destination)
            self.write_download(url, destination)
            barrier.wait(timeout=5)

        with patch.object(download, 'download_file', side_effect=concurrent_download), \
                ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(download.download_ip_databases, self.base) for _ in range(2)]
            for future in futures:
                future.result(timeout=10)
        self.assertEqual(len(set(paths)), 2)
        self.assertEqual(target.read_bytes(), self.files[DB_URL][2])
        self.assertEqual(list(target.parent.glob(DB_FILENAME + '.*')), [])

    def test_hung_download_times_out_preserves_previous_file_and_cleans_temp(self) -> None:
        self.seed_bundled_files()
        target = self.base / 'geoip' / DB_FILENAME
        target.write_bytes(b'previous')
        port = start_blackhole_server(self)

        with patch.object(download, 'DB_URL', f'http://127.0.0.1:{port}/{DB_FILENAME}'), \
                patch.object(file_utils, 'DEFAULT_DOWNLOAD_TIMEOUT', (0.5, 0.2)), \
                self.assertRaises(requests.exceptions.ReadTimeout):
            download.download_ip_databases(self.base)

        self.assertEqual(target.read_bytes(), b'previous')
        self.assertEqual(list(target.parent.glob(DB_FILENAME + '.*')), [])
