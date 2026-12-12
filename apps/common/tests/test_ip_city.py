import mmap
import struct
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils.translation import gettext

from common.utils.ip import utils as ip_utils
from common.utils.ip.geoip import utils as geoip_utils
from common.utils.ip.geoip.const import DB_FILENAME as GEOLITE_FILENAME
from common.utils.ip.ip2region import utils as ip2region_utils
from common.utils.ip.ip2region.const import get_db_filename
from .ip_database_fixtures import make_xdb


@override_settings(LANGUAGE_CODE='zh-hans')
class IpCityLookupTests(SimpleTestCase):
    def test_domestic_city_uses_ip2region(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher') as factory, \
                patch.object(ip_utils, 'get_ip_city_by_geoip') as geoip:
            factory.return_value.search.return_value = '中国|广东省|广州市|移动|CN'
            self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), '广州')
            factory.assert_called_once_with(4)
            geoip.assert_not_called()

    def test_domestic_ipv6_city_uses_ipv6_database(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher') as factory:
            factory.return_value.search.return_value = '中国|广东省|深圳市|电信|CN'
            self.assertEqual(ip_utils.get_ip_city('240e:3b7:3272:d8d0::1'), '深圳')
            factory.assert_called_once_with(6)

    def test_ipv4_mapped_ipv6_uses_ipv4_database(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher') as factory:
            factory.return_value.search.return_value = '中国|广东省|广州市|移动|CN'
            self.assertEqual(ip_utils.get_ip_city('::ffff:120.235.190.31'), '广州')
            factory.assert_called_once_with(4)
            factory.return_value.search.assert_called_once_with('120.235.190.31')

    def test_two_character_city_name_is_preserved(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher') as factory:
            factory.return_value.search.return_value = '中国|云南省|芒市|移动|CN'
            self.assertEqual(ip_utils.get_ip_city('240e::1'), '芒市')

    def test_missing_overseas_or_incomplete_result_falls_back(self) -> None:
        for region in ('', 'United States|California|San Jose|0|US', '中国|0|0|移动|CN', 'invalid'):
            with self.subTest(region=region), \
                    patch.object(ip2region_utils, 'get_ip2region_searcher') as factory, \
                    patch.object(ip_utils, 'get_ip_city_by_geoip', return_value='GeoLite city'):
                factory.return_value.search.return_value = region
                self.assertEqual(ip_utils.get_ip_city('8.8.8.8'), 'GeoLite city')

    def test_missing_city_uses_province(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher') as factory:
            factory.return_value.search.return_value = '中国|广东省|0|移动|CN'
            self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), '广东省')

    def test_unavailable_database_falls_back(self) -> None:
        with patch.object(ip2region_utils, 'get_ip2region_searcher', side_effect=FileNotFoundError), \
                patch.object(ip_utils, 'get_ip_city_by_geoip', return_value='GeoLite city'), \
                self.assertLogs(ip2region_utils.logger, level='WARNING'):
            self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), 'GeoLite city')

    @override_settings(LANGUAGE_CODE='en')
    def test_non_chinese_language_keeps_geolite(self) -> None:
        with patch.object(ip_utils, 'get_ip_city_by_ip2region') as ip2region, \
                patch.object(ip_utils, 'get_ip_city_by_geoip', return_value='Guangzhou'):
            self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), 'Guangzhou')
            ip2region.assert_not_called()

    @override_settings(LANGUAGE_CODE='en')
    def test_private_and_invalid_addresses_do_not_open_database(self) -> None:
        with patch.object(ip_utils, 'get_ip_city_by_ip2region') as ip2region, \
                patch.object(ip_utils, 'get_ip_city_by_geoip') as geoip:
            for ip in ('10.0.0.1', '127.0.0.1', '::1', 'fd00::1'):
                city = ip_utils.get_ip_city(ip)
                self.assertIsInstance(city, str)
                self.assertEqual(city, gettext('LAN'))
            for ip in ('bad-address', '999.0.0.1'):
                city = ip_utils.get_ip_city(ip)
                self.assertIsInstance(city, str)
                self.assertEqual(city, gettext('Invalid ip'))
            city = ip_utils.get_ip_city('')
            self.assertIsInstance(city, str)
            self.assertEqual(city, gettext('Invalid address'))
            ip2region.assert_not_called()
            geoip.assert_not_called()

    def test_bundled_databases_share_read_only_mappings(self) -> None:
        for version, address in ((4, '120.235.190.31'), (6, '240e:3b7:3272:d8d0::1')):
            with self.subTest(version=version), TemporaryDirectory() as directory, \
                    patch.object(ip2region_utils, '__file__', str(Path(directory) / 'utils.py')):
                path = Path(directory) / get_db_filename(version)
                path.write_bytes(make_xdb(version))
                database = ip2region_utils.load_ip2region_database(path, version)
                try:
                    buffer = database.c_buffer
                    if not isinstance(buffer, mmap.mmap):
                        self.fail('Expected a file-backed IP database')
                    with memoryview(buffer) as view:
                        self.assertTrue(view.readonly)
                    with ThreadPoolExecutor(max_workers=8) as pool:
                        regions = list(pool.map(database.search, [address] * 64))
                    self.assertEqual(set(regions), {'中国|广东省|广州市|移动|CN'})
                finally:
                    database.close()
                with self.assertRaises(ValueError):
                    database.search(address)

    def test_atomic_replacement_keeps_in_flight_lookups_valid(self) -> None:
        with TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
                patch.object(ip2region_utils, '__file__', str(Path(directory) / 'utils.py')):
            path = Path(directory) / get_db_filename(4)
            path.write_bytes(make_xdb())
            lookup = ip2region_utils.get_ip2region_searcher
            lookup.cache_clear()
            self.addCleanup(lookup.cache_clear)
            previous = lookup(4)
            self.addCleanup(previous.close)
            replacement = path.with_suffix('.tmp')
            replacement.write_bytes(make_xdb(city='深圳市'))
            replacement.replace(path)
            self.assertIs(lookup(4), previous)
            lookup.cache_clear()
            current = lookup(4)
            self.addCleanup(current.close)
            self.assertIn('广州市', previous.search('120.235.190.31'))
            self.assertIn('深圳市', current.search('120.235.190.31'))

    def test_mapping_failure_uses_same_validated_database(self) -> None:
        with TemporaryDirectory() as directory, \
                patch.object(ip2region_utils, '__file__', str(Path(directory) / 'utils.py')), \
                patch.object(mmap, 'mmap', side_effect=OSError('mapping unavailable')), \
                self.assertLogs(ip2region_utils.logger, level='WARNING'):
            path = Path(directory) / get_db_filename(4)
            path.write_bytes(make_xdb())
            database = ip2region_utils.load_ip2region_database(path, 4)
            self.assertIsInstance(database.c_buffer, bytes)
            self.assertIn('广州市', database.search('120.235.190.31'))

    def test_custom_database_survives_in_place_updates(self) -> None:
        with TemporaryDirectory() as directory, override_settings(DATA_DIR=directory):
            path = Path(directory) / 'system' / get_db_filename(4)
            path.parent.mkdir()
            path.write_bytes(make_xdb())
            lookup = ip2region_utils.get_ip2region_searcher
            lookup.cache_clear()
            self.addCleanup(lookup.cache_clear)
            database = lookup(4)
            self.assertIsInstance(database.c_buffer, bytes)
            path.write_bytes(b'')
            self.assertIn('广州市', database.search('120.235.190.31'))

    def test_system_database_takes_precedence(self) -> None:
        for version in (4, 6):
            with self.subTest(version=version), TemporaryDirectory() as directory, \
                    override_settings(DATA_DIR=directory), \
                    patch.object(ip2region_utils, 'load_ip2region_database') as load:
                path = Path(directory) / 'system' / get_db_filename(version)
                path.parent.mkdir()
                path.touch()
                ip2region_utils.get_ip2region_searcher.cache_clear()
                try:
                    ip2region_utils.get_ip2region_searcher(version)
                    load.assert_called_once_with(path, version)
                finally:
                    ip2region_utils.get_ip2region_searcher.cache_clear()

    def test_corrupt_xdb_falls_back_to_geolite(self) -> None:
        header = struct.pack('<HHIIIHH', 3, 1, 0, 524544, 524544, 4, 4).ljust(256, b'\0')
        invalid_pointer_size = struct.pack('<HHIIIHH', 3, 1, 0, 0, 0, 4, 0).ljust(256, b'\0')
        for content in (b'', b'\0' * 19, header, invalid_pointer_size):
            with self.subTest(size=len(content)), TemporaryDirectory() as directory, \
                    override_settings(DATA_DIR=directory), \
                    patch.object(ip2region_utils, '__file__', str(Path(directory) / 'bundled/utils.py')), \
                    patch.object(ip_utils, 'get_ip_city_by_geoip', return_value='GeoLite city'), \
                    self.assertLogs(ip2region_utils.logger, level='WARNING'):
                path = Path(directory) / 'system' / get_db_filename(4)
                path.parent.mkdir()
                path.write_bytes(content)
                ip2region_utils.get_ip2region_searcher.cache_clear()
                try:
                    self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), 'GeoLite city')
                finally:
                    ip2region_utils.get_ip2region_searcher.cache_clear()

    def test_corrupt_xdb_override_uses_valid_bundled_copy(self) -> None:
        with TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
                patch.object(ip2region_utils, '__file__', str(Path(directory) / 'bundled/utils.py')), \
                patch.object(ip_utils, 'get_ip_city_by_geoip') as geoip, \
                self.assertLogs(ip2region_utils.logger, level='WARNING'):
            root = Path(directory)
            override = root / 'system' / get_db_filename(4)
            override.parent.mkdir()
            override.touch()
            bundled = root / 'bundled' / get_db_filename(4)
            bundled.parent.mkdir()
            bundled.write_bytes(make_xdb())
            ip2region_utils.get_ip2region_searcher.cache_clear()
            try:
                self.assertEqual(ip_utils.get_ip_city('120.235.190.31'), '广州')
                geoip.assert_not_called()
                self.assertEqual(override.read_bytes(), b'')
            finally:
                ip2region_utils.get_ip2region_searcher.cache_clear()


class GeoIpDatabaseTests(SimpleTestCase):
    def test_corrupt_override_uses_bundled_database(self) -> None:
        with TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
                patch.object(geoip_utils, 'reader', None), \
                patch.object(geoip_utils.geoip2.database, 'Reader', side_effect=[ValueError('bad MMDB'), object()]) as factory, \
                self.assertLogs(geoip_utils.logger, level='WARNING'):
            root = Path(directory)
            override = root / 'system' / GEOLITE_FILENAME
            override.parent.mkdir()
            override.write_bytes(b'corrupt')
            bundled = root / 'geoip' / GEOLITE_FILENAME
            bundled.parent.mkdir()
            bundled.touch()
            with patch.object(geoip_utils, '__file__', str(bundled.parent / 'utils.py')):
                geoip_utils.init_ip_reader()
            self.assertEqual(factory.call_args_list[1].args, (str(bundled),))
            self.assertEqual(override.read_bytes(), b'corrupt')

    def test_versioned_system_database_takes_precedence(self) -> None:
        with TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
                patch.object(geoip_utils, 'reader', None), \
                patch.object(geoip_utils.geoip2.database, 'Reader') as factory:
            path = Path(directory) / 'system' / GEOLITE_FILENAME
            path.parent.mkdir()
            path.touch()
            geoip_utils.init_ip_reader()
            factory.assert_called_once_with(str(path))

    def test_legacy_database_does_not_shadow_new_snapshot(self) -> None:
        with TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
                patch.object(geoip_utils, 'reader', None), \
                patch.object(geoip_utils.geoip2.database, 'Reader') as factory:
            root = Path(directory)
            old = root / 'system' / 'GeoLite2-City.mmdb'
            old.parent.mkdir()
            old.touch()
            bundled = root / 'geoip' / GEOLITE_FILENAME
            bundled.parent.mkdir()
            bundled.touch()
            with patch.object(geoip_utils, '__file__', str(bundled.parent / 'utils.py')):
                geoip_utils.init_ip_reader()
            factory.assert_called_once_with(str(bundled))
